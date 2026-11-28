"""Start the packaged binary from its release folder and check it answers.

usage: python packaging/smoke_test.py <release-folder>
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path


DXF = (
    "0\nSECTION\n2\nENTITIES\n0\nLINE\n8\n0\n10\n0\n20\n0\n30\n0\n11\n100\n21\n50\n31\n0\n"
    "0\nTEXT\n8\n0\n10\n0\n20\n60\n30\n0\n40\n5\n1\nM251\n0\nENDSEC\n0\nEOF\n"
).encode()


def check_drawings(port: int) -> None:
    """Upload a tiny DXF and ask for its preview: proves ezdxf and its data files are really inside the binary."""
    boundary = "----smoke"
    fields = {"title": "smoke", "tags": "251", "kind": ""}
    body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items())
    body += f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.dxf"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode() + DXF + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/admin/drawings", data=body, method="POST",
                                 headers={"Authorization": "Bearer smoke-token", "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        rec = json.load(r)
    assert rec["current"]["preview"] == "svg" and not rec["current"]["error"], rec
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/drawings/{rec['id']}/preview", timeout=30) as r:
        assert b"<svg" in r.read()
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/drawings/qr?tag=251", timeout=10) as r:
        assert b"<svg" in r.read()
    print("drawings preview + QR ok")


def check_admin_extras(port: int) -> None:
    """Version in the health data, an automatic backup can be made, the expert knowledge opens as text."""
    def call(method: str, path: str, body: bytes | None = None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method, headers={"Authorization": "Bearer smoke-token", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
        h = json.load(r)
    assert h.get("version") and h.get("version_label"), h
    ota = call("GET", "/api/admin/upgrade/status")
    expected_platform = "windows-x64" if sys.platform == "win32" else "linux-x64"
    assert ota["supported"] and ota["platform"] == expected_platform, ota
    assert ota.get("build") and ota.get("commit") and ota.get("date"), ota
    print("local OTA endpoint ok:", ota["platform"], ota["version"], ota["build"], ota["commit"])
    res = call("POST", "/api/admin/backups/run", b"{}")
    assert res["items"] and res["items"][0]["name"].endswith(".zip"), res
    ex = call("GET", "/api/admin/expert/text")
    assert ex["text"].startswith("# ") and "# 症状对应" in ex["text"], ex["text"][:80]
    print("admin extras ok, version", h["version"])



def check_local_ota_restart(folder: Path, port: int, env: dict, proc: subprocess.Popen, exe: Path) -> None:
    """Exercise the real admin upload/apply path and verify the detached updater restarts the binary."""
    platform_name = "windows-x64" if sys.platform == "win32" else "linux-x64"
    helper_name = "ota_apply.ps1" if sys.platform == "win32" else "ota_apply.sh"
    helper = folder / helper_name
    build_info_path = folder / "_internal" / "app" / "build_info.json"
    build_info = json.loads(build_info_path.read_text(encoding="utf-8"))
    version = build_info.get("version") or "V1.01"
    commit = build_info.get("commit") or ""
    assert commit, "build metadata does not contain a commit for OTA base validation"
    helper_bytes = helper.read_bytes()
    manifest = {
        "format": "bpq-ota-v2",
        "app_id": "bpq",
        "platform": platform_name,
        "version": version,
        "min_version": "V1.01",
        "full_update": False,
        "base_version": version,
        "base_build": str(build_info.get("build") or ""),
        "base_commit": commit,
        "build": str(build_info.get("build") or ""),
        "commit": commit,
        "date": str(build_info.get("date") or ""),
        "helper_sha256": hashlib.sha256(helper_bytes).hexdigest(),
        "files": {},
        "deletes": [],
    }
    package_suffix = ".zip" if sys.platform == "win32" else ".tar.gz"
    with tempfile.TemporaryDirectory(prefix="bpq-ota-smoke-") as tmp:
        package = Path(tmp) / ("ota-smoke" + package_suffix)
        manifest_raw = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if sys.platform == "win32":
            with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                archive.writestr("manifest.json", manifest_raw)
                archive.writestr("files.sha256", b"")
                archive.writestr("delete.list", b"")
                archive.writestr(helper_name, helper_bytes)
        else:
            with tarfile.open(package, "w:gz") as archive:
                for name, raw in (
                    ("manifest.json", manifest_raw),
                    ("files.sha256", b""),
                    ("delete.list", b""),
                ):
                    item = tarfile.TarInfo(name)
                    item.size = len(raw)
                    archive.addfile(item, io.BytesIO(raw))
                archive.add(helper, arcname=helper_name)

        boundary = "----bpq-ota-smoke"
        filename = "ota-smoke" + package_suffix
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + package.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
        upload_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/admin/upgrade/upload",
            data=body,
            method="POST",
            headers={
                "Authorization": "Bearer smoke-token",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        with urllib.request.urlopen(upload_req, timeout=60) as response:
            uploaded = json.load(response)
        assert uploaded["ok"] and uploaded["manifest"]["base_commit"] == commit, uploaded

        apply_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/admin/upgrade/apply",
            data=json.dumps({"package_id": uploaded["package_id"]}).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer smoke-token",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(apply_req, timeout=30) as response:
            started = json.load(response)
        assert started["ok"], started

        log_path = folder / ".ota-update.log"
        deadline = time.monotonic() + 150
        restarted = False
        last_health = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as response:
                    last_health = json.load(response)
            except OSError:
                pass
            try:
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                log_text = ""
            # The helper writes its success line only after a newly started process answers /api/health.
            if f"OTA {version}" in log_text and last_health and last_health.get("ok") and last_health.get("version") == version:
                restarted = True
                break
            time.sleep(1)
        if not restarted:
            detail = log_path.read_text(encoding="utf-8", errors="replace")[-5000:] if log_path.exists() else "(OTA log missing)"
            console_log_path = folder / ".ota-helper-console.log"
            if console_log_path.exists():
                detail += "\n\nPowerShell helper console log:\n" + console_log_path.read_text(encoding="utf-8", errors="replace")[-5000:]
            raise AssertionError(
                f"OTA helper did not restart the packaged app and pass health check; "
                f"old launcher exit={proc.poll()}, health={last_health!r}\n{detail}"
            )
        assert "Upgrade request accepted" in log_text, log_text[-1500:]
        print("local OTA upload/apply + automatic restart ok:", platform_name, version)


def check_graceful_shutdown(port: int) -> None:
    """Verify a hidden/detached post-OTA process can be stopped through the admin API."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/admin/shutdown",
        data=b"{}",
        method="POST",
        headers={"Authorization": "Bearer smoke-token", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as response:
        result = json.load(response)
    assert result.get("ok"), result
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2):
                pass
        except OSError:
            print("graceful shutdown endpoint ok")
            return
        time.sleep(0.5)
    raise AssertionError("Graceful shutdown request was accepted but the server still responds to health checks")


def kill_packaged_processes(exe: Path, proc: subprocess.Popen) -> None:
    """Clean both the original launcher and the process spawned by the OTA helper."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        subprocess.run(["taskkill", "/F", "/T", "/IM", exe.name], capture_output=True)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    target = exe.resolve()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            process_exe = (entry / "exe").resolve()
            if process_exe == target:
                os.kill(int(entry.name), 15)
        except (OSError, ProcessLookupError):
            continue

def main() -> int:
    folder = Path(sys.argv[1]).resolve()
    exe = next(p for p in folder.glob("fault-assistant*") if p.is_file() and p.suffix in ("", ".exe"))
    assert (folder / "_internal").is_dir(), "PyInstaller onedir _internal folder is missing"
    pyc_files = list((folder / "_internal").rglob("*.pyc"))
    assert len(pyc_files) >= 20, f"Python modules were not collected as individual .pyc files: {len(pyc_files)}"
    expected_helpers = {"upgrade.ps1", "ota_apply.ps1"} if sys.platform == "win32" else {"upgrade.sh", "ota_apply.sh"}
    unexpected_helpers = {"upgrade.sh", "ota_apply.sh"} if sys.platform == "win32" else {"upgrade.ps1", "ota_apply.ps1"}
    assert all((folder / name).is_file() for name in expected_helpers), "Current-platform helper scripts are missing"
    assert not any((folder / name).exists() for name in unexpected_helpers), "Installer contains scripts for another platform"
    assert not (folder / "使用说明.txt").exists() and not (folder / "版本.txt").exists(), "Root TXT docs should be shown in the admin page, not shipped separately"
    port = 18080
    env = {**os.environ, "PORT": str(port), "LLM_PROVIDER": "none", "ADMIN_TOKEN": "smoke-token"}
    # Log to a file, not a pipe: on Windows the real server is a child of the PyInstaller launcher
    # and can keep a pipe open after the launcher is killed, which would hang this script.
    # Simulate an older installation carrying release docs and scripts for the other OS.
    (folder / "版本.txt").write_text("旧版本信息", encoding="utf-8")
    (folder / "使用说明.txt").write_text("旧版说明", encoding="utf-8")
    obsolete_helpers = ("upgrade.sh", "ota_apply.sh") if sys.platform == "win32" else ("upgrade.ps1", "ota_apply.ps1")
    for name in obsolete_helpers:
        (folder / name).write_text("# obsolete helper", encoding="utf-8")
    log_path = Path(tempfile.gettempdir()) / "fault-assistant-smoke.log"
    log = open(log_path, "wb")
    proc = subprocess.Popen([str(exe)], cwd=folder, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        health = None
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                    health = json.load(r)
                    break
            except OSError:
                time.sleep(1)
        if not health:
            print("binary did not come up")
            return 1
        print("health:", json.dumps(health))  # ascii only: the Windows console cannot print the full-width brackets
        assert health["ok"] and health["series"] >= 3 and health["entries"] > 200, health
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
            assert "<title>" in r.read().decode("utf-8")
        check_drawings(port)
        check_admin_extras(port)
        backup_root = folder / ".update-backup"
        backup_root.mkdir(exist_ok=True)
        old_backup_names = ["20000101-000000", "20010101-000000", "20020101-000000", "20030101-000000"]
        for name in old_backup_names:
            (backup_root / name).mkdir(exist_ok=True)
        check_local_ota_restart(folder, port, env, proc, exe)
        remaining_backups = sorted(p.name for p in backup_root.iterdir() if p.is_dir())
        assert len(remaining_backups) == 3, f"Expected exactly 3 retained update backups, got {remaining_backups}"
        assert old_backup_names[0] not in remaining_backups, f"The oldest update backup was not pruned: {remaining_backups}"
        print("update backup retention ok:", remaining_backups)
        obsolete_names = {"版本.txt", "使用说明.txt", *obsolete_helpers}
        leftovers = sorted(name for name in obsolete_names if (folder / name).exists())
        assert not leftovers, f"Legacy release files were not removed after successful OTA: {leftovers}"
        print("legacy release file cleanup ok")
        check_graceful_shutdown(port)
        print("smoke test passed")
        return 0
    finally:
        kill_packaged_processes(exe, proc)
        log.close()
        print(log_path.read_text(encoding="utf-8", errors="replace")[-1500:].encode("ascii", "replace").decode())


if __name__ == "__main__":
    sys.exit(main())
