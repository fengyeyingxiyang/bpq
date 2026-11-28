"""Build a platform-specific OTA archive from the PyInstaller one-file binary."""
from __future__ import annotations

import hashlib
import json
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # scripts launched from packaging/ must still import the app package
DIST = ROOT / "dist"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build(platform_name: str) -> Path:
    if platform_name == "windows-x64":
        binary = DIST / "fault-assistant.exe"
        helper = ROOT / "ota_apply.ps1"
        archive_path = DIST / "release" / "fault-assistant-ota-windows-x64.zip"
    elif platform_name == "linux-x64":
        binary = DIST / "fault-assistant"
        helper = ROOT / "ota_apply.sh"
        archive_path = DIST / "release" / "fault-assistant-ota-linux-x64.tar.gz"
    else:
        raise ValueError(f"unsupported platform: {platform_name}")
    if not binary.is_file() or not helper.is_file():
        raise FileNotFoundError("PyInstaller binary or platform OTA helper is missing")
    info_path = ROOT / "app" / "build_info.json"
    info = json.loads(info_path.read_text(encoding="utf-8")) if info_path.is_file() else {}
    from app.version import BASE_VERSION

    files = {
        binary.name: {"size": binary.stat().st_size, "sha256": _sha256(binary)},
        helper.name: {"size": helper.stat().st_size, "sha256": _sha256(helper)},
    }
    manifest = {
        "format": "bpq-ota-v1",
        "app_id": "bpq",
        "platform": platform_name,
        "version": info.get("version") or BASE_VERSION,
        "min_version": BASE_VERSION,
        "build": str(info.get("build") or ""),
        "commit": str(info.get("commit") or ""),
        "date": str(info.get("date") or ""),
        "files": files,
    }
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if platform_name == "windows-x64":
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            archive.writestr("manifest.json", manifest_bytes)
            archive.write(binary, binary.name)
            archive.write(helper, helper.name)
    else:
        import io
        with tarfile.open(archive_path, "w:gz") as archive:
            info_tar = tarfile.TarInfo("manifest.json")
            info_tar.size = len(manifest_bytes)
            archive.addfile(info_tar, io.BytesIO(manifest_bytes))
            archive.add(binary, arcname=binary.name)
            archive.add(helper, arcname=helper.name)
    print(f"built OTA {archive_path} ({archive_path.stat().st_size // 1024} KB)")
    return archive_path


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python packaging/make_ota.py windows-x64|linux-x64")
    build(sys.argv[1])
