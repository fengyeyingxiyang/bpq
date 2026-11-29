import hashlib
import io
import json
import tarfile
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import main
from app.routes_upgrade import OTAValidationError, validate_ota_archive


def _payload(platform="windows-x64", binary=b"new-runtime", helper=b"helper-script"):
    return (
        "fault-assistant.exe" if platform == "windows-x64" else "fault-assistant",
        binary,
        "ota_apply.ps1" if platform == "windows-x64" else "ota_apply.sh",
        helper,
    )


def _manifest(platform="windows-x64", version="V1.02", min_version="V1.01",
              binary=b"new-runtime", helper=b"helper-script", full_update=True,
              base_commit=""):
    binary_name, binary_data, helper_name, helper_data = _payload(platform, binary, helper)
    files = {
        binary_name: {"size": len(binary_data), "sha256": hashlib.sha256(binary_data).hexdigest()},
        "_internal/app/main.py": {"size": 8, "sha256": hashlib.sha256(b"app-code").hexdigest()},
    }
    return {
        "format": "bpq-ota-v2", "app_id": "bpq", "platform": platform,
        "version": version, "min_version": min_version, "full_update": full_update,
        "base_version": "V1.01" if base_commit else "",
        "base_build": "old-build" if base_commit else "",
        "base_commit": base_commit,
        "helper_sha256": hashlib.sha256(helper_data).hexdigest(),
        "files": files, "deletes": ["_internal/old_module.py"],
    }, {
        binary_name: binary_data,
        "_internal/app/main.py": b"app-code",
    }, helper_name, helper_data


def _metadata(manifest):
    checksums = "".join(
        f"{manifest['files'][name]['sha256']}  payload/{name}\n"
        for name in sorted(manifest["files"])
    ).encode()
    deletes = "".join(name + "\n" for name in sorted(manifest["deletes"])).encode()
    return checksums, deletes


def _write_zip(path, manifest, files, helper_name, helper_data):
    checksums, deletes = _metadata(manifest)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("files.sha256", checksums)
        archive.writestr("delete.list", deletes)
        archive.writestr(helper_name, helper_data)
        for name, payload in files.items():
            archive.writestr("payload/" + name, payload)


def _write_tar(path, manifest, files, helper_name, helper_data):
    with tarfile.open(path, "w:gz") as archive:
        for name, raw in (
            ("manifest.json", json.dumps(manifest).encode()),
            ("files.sha256", _metadata(manifest)[0]),
            ("delete.list", _metadata(manifest)[1]),
            (helper_name, helper_data),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
        for name, payload in files.items():
            info = tarfile.TarInfo("payload/" + name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))


def test_valid_windows_full_package_checks_all_hashes(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files, helper, helper_data = _manifest()
    _write_zip(path, manifest, files, helper, helper_data)
    checked = validate_ota_archive(path, "windows-x64", "V1.01")
    assert checked["version"] == "V1.02"
    assert checked["full_update"] is True



@pytest.mark.parametrize("platform_name", ["windows-x64", "linux-x64"])
def test_zero_byte_runtime_marker_file_is_valid(tmp_path, platform_name):
    """PyInstaller bundles may contain zero-byte PEP 561 marker files such as certifi/py.typed."""
    path = tmp_path / ("update.zip" if platform_name == "windows-x64" else "update.tar.gz")
    manifest, files, helper, helper_data = _manifest(platform_name)
    marker = "_internal/certifi/py.typed"
    empty_hash = hashlib.sha256(b"").hexdigest()
    manifest["files"][marker] = {"size": 0, "sha256": empty_hash}
    files[marker] = b""

    if platform_name == "windows-x64":
        _write_zip(path, manifest, files, helper, helper_data)
    else:
        _write_tar(path, manifest, files, helper, helper_data)

    checked = validate_ota_archive(path, platform_name, "V1.01")
    assert checked["files"][marker]["size"] == 0
    assert checked["files"][marker]["sha256"] == empty_hash

def test_valid_linux_delta_requires_exact_base_commit(tmp_path):
    path = tmp_path / "update.tar.gz"
    manifest, files, helper, helper_data = _manifest(
        "linux-x64", full_update=False, base_commit="abc123"
    )
    _write_tar(path, manifest, files, helper, helper_data)
    checked = validate_ota_archive(path, "linux-x64", "V1.01", "abc123")
    assert checked["platform"] == "linux-x64"
    with pytest.raises(OTAValidationError, match="基准不一致"):
        validate_ota_archive(path, "linux-x64", "V1.01", "different")

def test_same_display_version_delta_is_allowed_with_matching_base(tmp_path):
    """V1.01 can receive an OTA built from a newer commit; commit identity, not UI version, gates the delta."""
    path = tmp_path / "same-version-update.zip"
    manifest, files, helper, helper_data = _manifest(
        "windows-x64", version="V1.01", min_version="V1.01",
        full_update=False, base_commit="same-version-base",
    )
    _write_zip(path, manifest, files, helper, helper_data)
    checked = validate_ota_archive(path, "windows-x64", "V1.01", "same-version-base")
    assert checked["version"] == "V1.01"
    assert checked["full_update"] is False
    with pytest.raises(OTAValidationError, match="基准不一致"):
        validate_ota_archive(path, "windows-x64", "V1.01", "other-base")


def test_reject_wrong_platform(tmp_path):
    path = tmp_path / "update.tar.gz"
    manifest, files, helper, helper_data = _manifest("linux-x64")
    manifest["platform"] = "windows-x64"
    _write_tar(path, manifest, files, helper, helper_data)
    with pytest.raises(OTAValidationError, match="平台不匹配"):
        validate_ota_archive(path, "linux-x64", "V1.01")


def test_reject_tampered_payload(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files, helper, helper_data = _manifest()
    files["fault-assistant.exe"] = b"modified"
    _write_zip(path, manifest, files, helper, helper_data)
    with pytest.raises(OTAValidationError, match="完整性校验失败"):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_downgrade(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files, helper, helper_data = _manifest(version="V1.00", min_version="V1.00")
    _write_zip(path, manifest, files, helper, helper_data)
    with pytest.raises(OTAValidationError, match="不允许降级"):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_newer_minimum_version(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files, helper, helper_data = _manifest(min_version="V1.03")
    _write_zip(path, manifest, files, helper, helper_data)
    with pytest.raises(OTAValidationError, match="最低版本"):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_unsafe_nested_path(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files, helper, helper_data = _manifest()
    files["../evil.txt"] = b"evil"
    manifest["files"]["../evil.txt"] = {
        "size": 4, "sha256": hashlib.sha256(b"evil").hexdigest()
    }
    _write_zip(path, manifest, files, helper, helper_data)
    with pytest.raises(OTAValidationError):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_checksum_manifest_mismatch(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files, helper, helper_data = _manifest()
    manifest["files"]["fault-assistant.exe"]["sha256"] = "0" * 64
    _write_zip(path, manifest, files, helper, helper_data)
    with pytest.raises(OTAValidationError):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_modified_updater_helper(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files, helper, helper_data = _manifest()
    _write_zip(path, manifest, files, helper, b"changed-helper")
    with pytest.raises(OTAValidationError, match="辅助脚本"):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_upgrade_routes_are_admin_protected():
    main._hits.clear()
    main._admin_fail.clear()
    with TestClient(main.app) as client:
        assert client.get("/api/admin/upgrade/status").status_code == 401
        response = client.get("/api/admin/upgrade/status", headers={"Authorization": "Bearer test-token"})
        assert response.status_code == 200
        assert response.json()["supported"] is False


def test_ota_log_is_written_and_flushed(tmp_path):
    from app.routes_upgrade import _append_ota_log

    log = tmp_path / ".ota-update.log"
    assert _append_ota_log(log, "Upgrade request accepted; version=V1.02") is True
    content = log.read_text(encoding="utf-8")
    assert "Upgrade request accepted; version=V1.02" in content
    assert content.startswith("[")



def test_windows_updater_helper_is_ascii_and_has_explicit_handshake():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    helper = (root / "ota_apply.ps1").read_bytes()
    assert all(byte < 128 for byte in helper)
    source = helper.decode("ascii")
    assert "BPQ_OTA_HELPER_READY" in source
    assert "Get-SafePath" in source


def test_windows_updater_preflight_runs_before_process_launch(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.routes_upgrade import _powershell_preflight

    helper = tmp_path / "ota_apply.ps1"
    helper.write_text("Write-Output 'safe'", encoding="ascii")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout="BPQ_OTA_PARSE_OK", stderr="")

    monkeypatch.setattr("app.routes_upgrade.subprocess.run", fake_run)
    log = tmp_path / ".ota-update.log"
    assert _powershell_preflight(helper, "powershell.exe", log) is True
    assert calls
    assert "-EncodedCommand" in calls[0][0]
    assert "PowerShell syntax preflight passed." in log.read_text(encoding="utf-8")


def test_windows_updater_preflight_failure_keeps_old_process_running(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.routes_upgrade import _powershell_preflight

    helper = tmp_path / "ota_apply.ps1"
    helper.write_text("this is not valid powershell", encoding="ascii")
    monkeypatch.setattr(
        "app.routes_upgrade.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="ParserError"),
    )
    log = tmp_path / ".ota-update.log"
    assert _powershell_preflight(helper, "powershell.exe", log) is False
    logged = log.read_text(encoding="utf-8")
    assert "preflight FAILED" in logged
    assert "old application was NOT stopped" in logged



def test_windows_updater_preflight_happens_before_process_shutdown():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "routes_upgrade.py").read_text(encoding="utf-8")
    preflight = source.index("if not _powershell_preflight")
    process_start = source.index("subprocess.Popen(", preflight)
    process_shutdown = source.index("os.kill(pid, signal.SIGTERM)", preflight)
    assert preflight < process_start < process_shutdown


def test_windows_updater_avoids_reserved_powershell_pid_parameter():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    helper = (root / "ota_apply.ps1").read_text(encoding="utf-8")
    launcher = (root / "app" / "routes_upgrade.py").read_text(encoding="utf-8")
    assert "$OldProcessId" in helper
    assert "[int]$ParentPid" not in helper
    assert '"-OldProcessId", str(pid)' in launcher



def test_windows_updater_uses_explicit_process_start_and_logs_diagnostics():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    helper = (root / "ota_apply.ps1").read_text(encoding="ascii")
    assert "System.Diagnostics.ProcessStartInfo" in helper
    assert "UseShellExecute = $false" in helper
    assert "WorkingDirectory = $fullWorkingDirectory" in helper
    assert "Process start exception" in helper
    assert "Exception details:" in helper
    assert "Start-Process" not in helper



def test_windows_updater_does_not_shadow_executable_target_variable():
    from pathlib import Path
    import re

    root = Path(__file__).resolve().parents[1]
    helper = (root / "ota_apply.ps1").read_text(encoding="ascii")
    # PowerShell variable names are case-insensitive. The executable path may
    # be assigned twice (before and after resolving InstallDir), but the file
    # swap loop must use a different variable name.
    target_assignments = re.findall(r"(?im)^\s*(\$[A-Za-z_][A-Za-z0-9_]*)\s*=", helper)
    assert sum(name.casefold() == "$target" for name in target_assignments) == 2
    assert "$destinationPath = Get-SafePath $InstallDir $rel" in helper
    assert "$Target = Join-Path $InstallDir 'fault-assistant.exe'" in helper


def test_health_endpoint_exposes_build_identity_for_ota_verification():
    from app.version import info

    with TestClient(main.app) as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    health = response.json()
    assert health["build"] == info()["build"]
    assert health["commit"] == info()["commit"]


def test_windows_updater_captures_startup_output_and_checks_process_identity():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    helper = (root / "ota_apply.ps1").read_text(encoding="ascii")
    health = (root / "app" / "routes_public.py").read_text(encoding="utf-8")
    assert "$startInfo.RedirectStandardOutput = $true" in helper
    assert "$startInfo.RedirectStandardError = $true" in helper
    assert "$process.BeginOutputReadLine()" in helper
    assert "$process.BeginErrorReadLine()" in helper
    assert "BpqOtaOutputLogger" in helper
    assert "Add-Type -TypeDefinition" in helper
    assert "$stdoutHandler" not in helper
    assert "$stderrHandler" not in helper
    assert "Get-NetTCPConnection -LocalPort $Port -State Listen" in helper
    assert "[string]$health.commit -eq [string]$manifest.commit" in helper
    assert "healthySince" in helper
    assert '"commit": version.info()["commit"]' in health


def test_full_ota_can_skip_intermediate_patch_versions(tmp_path):
    path = tmp_path / "full-v1.13.zip"
    manifest, files, helper, helper_data = _manifest(
        "windows-x64", version="V1.13", min_version="V1.01",
        full_update=True, base_commit="",
    )
    _write_zip(path, manifest, files, helper, helper_data)
    checked = validate_ota_archive(
        path, "windows-x64", current_version="V1.11", current_commit="commit-of-v1.11"
    )
    assert checked["version"] == "V1.13"
    assert checked["full_update"] is True



@pytest.mark.parametrize("platform_name", ["windows-x64", "linux-x64"])
def test_github_actions_artifact_zip_is_unwrapped_to_the_real_ota(tmp_path, platform_name):
    from app.routes_upgrade import _unwrap_github_artifact_ota

    manifest, files, helper, helper_data = _manifest(
        platform_name, version="V1.13", full_update=True
    )
    ext = ".zip" if platform_name == "windows-x64" else ".tar.gz"
    inner_name = f"fault-assistant-ota-full-{platform_name}{ext}"
    inner = tmp_path / inner_name
    if platform_name == "windows-x64":
        _write_zip(inner, manifest, files, helper, helper_data)
    else:
        _write_tar(inner, manifest, files, helper, helper_data)

    container = tmp_path / "downloaded-actions-artifact.zip"
    with zipfile.ZipFile(container, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(inner, inner_name)

    destination = tmp_path / ("package.zip" if platform_name == "windows-x64" else "package.tar.gz")
    if platform_name == "windows-x64":
        destination.write_bytes(container.read_bytes())
        extracted = _unwrap_github_artifact_ota(destination, destination, platform_name)
    else:
        extracted = _unwrap_github_artifact_ota(container, destination, platform_name)

    assert extracted is True
    checked = validate_ota_archive(destination, platform_name, "V1.13", "different-build-commit")
    assert checked["version"] == "V1.13"
    assert checked["full_update"] is True


def test_github_artifact_full_installer_is_not_mistaken_for_an_ota(tmp_path):
    from app.routes_upgrade import _unwrap_github_artifact_ota

    container = tmp_path / "installer-artifact.zip"
    with zipfile.ZipFile(container, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("fault-assistant-windows-x64.zip", b"installer")
    destination = tmp_path / "package.zip"
    with pytest.raises(OTAValidationError, match="完整安装包，不是 OTA"):
        _unwrap_github_artifact_ota(container, destination, "windows-x64")


def test_linux_updater_rejects_non_regular_tar_entries_before_extracting(tmp_path):
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    helper = (root / "ota_apply.sh").read_text(encoding="utf-8")
    guard = 'tar -tvzf "$PACKAGE" | awk \'substr($0, 1, 1) != "-" { exit 1 }\''
    assert guard in helper

    archive = tmp_path / "malicious.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        link = tarfile.TarInfo("payload/_internal/redirect")
        link.type = tarfile.SYMTYPE
        link.linkname = "/tmp/outside"
        tar.addfile(link)
    result = subprocess.run(
        ["bash", "-o", "pipefail", "-c",
         'tar -tvzf "$1" | awk \'substr($0, 1, 1) != "-" { exit 1 }\'',
         "test", str(archive)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0


def test_linux_updater_validates_archive_before_waiting_for_service_shutdown():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    source = (root / "ota_apply.sh").read_text(encoding="utf-8")
    archive_validation = source.index('tar -tzf "$PACKAGE"')
    metadata_validation = source.index('grep -Fq \'"format": "bpq-ota-v2"\'')
    base_validation = source.index('if [[ -z "$full_update" ]]')
    process_wait = source.index("while parent_is_running")
    assert archive_validation < metadata_validation < base_validation < process_wait
