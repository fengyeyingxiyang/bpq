"""Start the packaged binary from its release folder and check it answers.

usage: python packaging/smoke_test.py <release-folder>
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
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
    print("local OTA endpoint ok:", ota["platform"], ota["version"])
    res = call("POST", "/api/admin/backups/run", b"{}")
    assert res["items"] and res["items"][0]["name"].endswith(".zip"), res
    ex = call("GET", "/api/admin/expert/text")
    assert ex["text"].startswith("# ") and "# 症状对应" in ex["text"], ex["text"][:80]
    print("admin extras ok, version", h["version"])


def main() -> int:
    folder = Path(sys.argv[1]).resolve()
    exe = next(p for p in folder.glob("fault-assistant*") if p.is_file() and p.suffix in ("", ".exe"))
    assert (folder / "_internal").is_dir(), "PyInstaller onedir _internal folder is missing"
    pyc_files = list((folder / "_internal").rglob("*.pyc"))
    assert len(pyc_files) >= 20, f"Python modules were not collected as individual .pyc files: {len(pyc_files)}"
    assert not list((folder / "_internal").rglob("PYZ-00.pyz")), "PYZ archive defeats fine-grained Python module updates"
    assert (folder / "ota_apply.ps1").is_file() and (folder / "ota_apply.sh").is_file(), "OTA helper scripts are missing from the standalone installer"
    port = 18080
    env = {**os.environ, "PORT": str(port), "LLM_PROVIDER": "none", "ADMIN_TOKEN": "smoke-token"}
    # Log to a file, not a pipe: on Windows the real server is a child of the PyInstaller launcher
    # and can keep a pipe open after the launcher is killed, which would hang this script.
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
        print("smoke test passed")
        return 0
    finally:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        print(log_path.read_text(encoding="utf-8", errors="replace")[-1500:].encode("ascii", "replace").decode())


if __name__ == "__main__":
    sys.exit(main())
