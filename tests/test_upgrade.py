import hashlib
import json
import tarfile
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import main
from app.routes_upgrade import OTAValidationError, validate_ota_archive


def _manifest(platform="windows-x64", version="V1.02", min_version="V1.01", binary=b"new-binary", helper=b"helper"):
    binary_name = "fault-assistant.exe" if platform == "windows-x64" else "fault-assistant"
    helper_name = "ota_apply.ps1" if platform == "windows-x64" else "ota_apply.sh"
    files = {
        binary_name: {"size": len(binary), "sha256": hashlib.sha256(binary).hexdigest()},
        helper_name: {"size": len(helper), "sha256": hashlib.sha256(helper).hexdigest()},
    }
    return {
        "format": "bpq-ota-v1", "app_id": "bpq", "platform": platform,
        "version": version, "min_version": min_version, "files": files,
    }, {binary_name: binary, helper_name: helper}


def _write_zip(path, manifest, files):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for name, payload in files.items():
            archive.writestr(name, payload)


def _write_tar(path, manifest, files):
    import io
    with tarfile.open(path, "w:gz") as archive:
        raw = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
        for name, payload in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))


def test_valid_windows_package_checks_manifest_and_hashes(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files = _manifest()
    _write_zip(path, manifest, files)
    checked = validate_ota_archive(path, "windows-x64", "V1.01")
    assert checked["version"] == "V1.02"


def test_valid_linux_tar_package(tmp_path):
    path = tmp_path / "update.tar.gz"
    manifest, files = _manifest("linux-x64")
    _write_tar(path, manifest, files)
    assert validate_ota_archive(path, "linux-x64", "V1.01")["platform"] == "linux-x64"


def test_reject_wrong_platform(tmp_path):
    path = tmp_path / "update.tar.gz"
    manifest, files = _manifest("linux-x64")
    manifest["platform"] = "windows-x64"
    _write_tar(path, manifest, files)
    with pytest.raises(OTAValidationError, match="平台不匹配"):
        validate_ota_archive(path, "linux-x64", "V1.01")


def test_reject_tampered_binary(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files = _manifest()
    files["fault-assistant.exe"] = b"modified"
    _write_zip(path, manifest, files)
    with pytest.raises(OTAValidationError, match="完整性校验失败"):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_downgrade(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files = _manifest(version="V1.00", min_version="V1.00")
    _write_zip(path, manifest, files)
    with pytest.raises(OTAValidationError, match="不允许降级"):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_newer_minimum_version(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files = _manifest(min_version="V1.03")
    _write_zip(path, manifest, files)
    with pytest.raises(OTAValidationError, match="最低版本"):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_unexpected_archive_member(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files = _manifest()
    _write_zip(path, manifest, files)
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr("../../evil.txt", b"bad")
    with pytest.raises(OTAValidationError):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_reject_checksum_metadata_mismatch(tmp_path):
    path = tmp_path / "update.zip"
    manifest, files = _manifest()
    manifest["files"]["fault-assistant.exe"]["sha256"] = "0" * 64
    _write_zip(path, manifest, files)
    with pytest.raises(OTAValidationError, match="完整性校验失败"):
        validate_ota_archive(path, "windows-x64", "V1.01")


def test_upgrade_routes_are_admin_protected():
    main._hits.clear()
    main._admin_fail.clear()
    with TestClient(main.app) as client:
        assert client.get("/api/admin/upgrade/status").status_code == 401
        response = client.get("/api/admin/upgrade/status", headers={"Authorization": "Bearer test-token"})
        assert response.status_code == 200
        assert response.json()["supported"] is False
