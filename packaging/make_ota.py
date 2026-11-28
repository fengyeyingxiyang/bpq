"""Build file-level OTA packages from a PyInstaller onedir bundle."""
from __future__ import annotations
import argparse
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
BUNDLE = ROOT / "dist" / "fault-assistant"
DIST = ROOT / "dist"

def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


LEGACY_EMPTY_MARKERS = {"py.typed", "REQUESTED"}


def normalize_empty_marker_files(root: Path) -> list[str]:
    """Give legacy OTA validators a nonzero payload for empty package marker files.

    Older BPQ versions reject every zero-byte manifest entry. These two files are
    presence markers whose contents are not consumed at runtime or by metadata
    readers, so a single newline preserves their marker semantics while allowing
    those already-installed versions to accept the update.
    """
    normalized = []
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink() or path.name not in LEGACY_EMPTY_MARKERS:
            continue
        relative = path.relative_to(root).as_posix()
        if path.name == "REQUESTED" and ".dist-info/REQUESTED" not in relative:
            continue
        if path.stat().st_size == 0:
            path.write_bytes(b"\\n")
            normalized.append(relative)
    return normalized

def runtime_files(root: Path, platform_name: str) -> dict[str, Path]:
    exe = "fault-assistant.exe" if platform_name == "windows-x64" else "fault-assistant"
    result = {}
    for p in root.rglob("*"):
        # PyInstaller may emit Linux shared libraries as symlinks. The release
        # installer copies their target bytes into regular files, so OTA must
        # hash and ship those bytes instead of treating them as deleted files.
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            if rel == exe or rel.startswith("_internal/"):
                result[rel] = p
    if exe not in result or not any(x.startswith("_internal/") for x in result):
        raise RuntimeError(f"not an onedir bundle: {root}")
    return result

def safe_extract(archive: Path, target: Path) -> None:
    if archive.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive) as z:
            for item in z.infolist():
                name = item.filename.replace("\\", "/")
                p = PurePosixPath(name)
                mode = (item.external_attr >> 16) & 0o170000
                if p.is_absolute() or any(x in ("", ".", "..") for x in p.parts) or mode == 0o120000:
                    raise ValueError(f"unsafe baseline archive path: {name}")
            z.extractall(target)
    else:
        with tarfile.open(archive, "r:gz") as t:
            for item in t.getmembers():
                p = PurePosixPath(item.name)
                if not (item.isfile() or item.isdir()) or p.is_absolute() or any(x in ("", ".", "..") for x in p.parts):
                    raise ValueError(f"unsafe baseline archive path: {item.name}")
            t.extractall(target)

def bundle_info(bundle: Path) -> dict:
    try:
        data = json.loads((bundle / "_internal" / "app" / "build_info.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def find_base(archive: Path, temp: Path, platform_name: str) -> Path | None:
    try:
        safe_extract(archive, temp)
    except (OSError, ValueError, zipfile.BadZipFile, tarfile.TarError):
        return None
    exe = "fault-assistant.exe" if platform_name == "windows-x64" else "fault-assistant"
    for candidate in temp.rglob(exe):
        if candidate.is_file() and (candidate.parent / "_internal").is_dir():
            return candidate.parent
    return None

def write_archive(platform_name: str, destination: Path, manifest_raw: bytes, checksums: bytes,
                  deletes_raw: bytes, helper: Path, changed: dict[str, Path]) -> None:
    helper_name = "ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh"
    if platform_name == "windows-x64":
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            z.writestr("manifest.json", manifest_raw)
            z.writestr("files.sha256", checksums)
            z.writestr("delete.list", deletes_raw)
            z.write(helper, helper_name)
            for rel, path in sorted(changed.items()):
                z.write(path, "payload/" + rel)
    else:
        with tarfile.open(destination, "w:gz") as t:
            for name, raw in (("manifest.json", manifest_raw), ("files.sha256", checksums), ("delete.list", deletes_raw)):
                info = tarfile.TarInfo(name); info.size = len(raw)
                t.addfile(info, io.BytesIO(raw))
            t.add(helper, arcname=helper_name)
            for rel, path in sorted(changed.items()):
                # TarFile.add() preserves symlinks by default. An OTA payload must
                # contain the resolved library bytes, matching make_release.py's
                # copytree() output and avoiding links to build-host paths.
                st = path.stat()
                item = tarfile.TarInfo("payload/" + rel)
                item.size = st.st_size
                item.mode = st.st_mode & 0o7777
                item.mtime = int(st.st_mtime)
                with path.open("rb") as stream:
                    t.addfile(item, stream)

def build(platform_name: str, base_archive: Path | None, output_name: str | None = None, force_full: bool = False) -> Path:
    if force_full:
        # A complete fallback package must never inherit a runner-cached OTA baseline.
        base_archive = None
    normalized_markers = normalize_empty_marker_files(BUNDLE)
    for name in normalized_markers:
        print(f"normalized empty package marker for legacy OTA compatibility: {name}")
    current = runtime_files(BUNDLE, platform_name)
    remaining_empty = sorted(name for name, path in current.items() if path.stat().st_size == 0)
    if remaining_empty:
        raise RuntimeError(
            "OTA compatibility check found unhandled zero-byte runtime files: "
            + ", ".join(remaining_empty)
        )
    try:
        info = json.loads((BUNDLE / "_internal" / "app" / "build_info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {}
    from app.version import BASE_VERSION
    base_info = {}
    baseline_hashes = {}
    if base_archive and base_archive.is_file():
        with tempfile.TemporaryDirectory(prefix="bpq-ota-base-") as tmp:
            base_bundle = find_base(base_archive, Path(tmp), platform_name)
            if base_bundle:
                base_info = bundle_info(base_bundle)
                if base_info.get("commit"):
                    baseline_hashes = {k: sha256(v) for k, v in runtime_files(base_bundle, platform_name).items()}
    expected_base_commit = os.environ.get("OTA_EXPECTED_BASE_COMMIT", "").strip()
    if expected_base_commit and not force_full and str(base_info.get("commit") or "") != expected_base_commit:
        raise RuntimeError(
            f"OTA baseline mismatch: expected {expected_base_commit}, "
            f"found {base_info.get('commit') or 'unknown'}"
        )
    current_hashes = {k: sha256(v) for k, v in current.items()}
    if baseline_hashes:
        changed = {k: v for k, v in current.items() if baseline_hashes.get(k) != current_hashes[k]}
        deleted = sorted(set(baseline_hashes) - set(current))
        full_update = False
    else:
        changed, deleted, full_update = dict(current), [], True
    helper = ROOT / ("ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh")
    file_info = {k: {"size": v.stat().st_size, "sha256": sha256(v)} for k, v in sorted(changed.items())}
    version = str(info.get("version") or BASE_VERSION)
    manifest = {
        "format": "bpq-ota-v2", "app_id": "bpq", "platform": platform_name,
        "version": version, "min_version": BASE_VERSION, "full_update": full_update,
        "base_version": str(base_info.get("version") or ""),
        "base_build": str(base_info.get("build") or ""),
        "base_commit": str(base_info.get("commit") or ""),
        "build": str(info.get("build") or ""), "commit": str(info.get("commit") or ""),
        "date": str(info.get("date") or ""), "helper_sha256": sha256(helper),
        "files": file_info, "deletes": deleted,
    }
    checksums = "".join(f"{v['sha256']}  payload/{k}\n" for k, v in file_info.items()).encode()
    delete_raw = "".join(k + "\n" for k in deleted).encode()
    raw = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    default_name = "fault-assistant-ota-windows-x64.zip" if platform_name == "windows-x64" else "fault-assistant-ota-linux-x64.tar.gz"
    name = output_name or default_name
    expected_suffix = ".zip" if platform_name == "windows-x64" else ".tar.gz"
    if Path(name).name != name or not name.endswith(expected_suffix):
        raise ValueError(f"unsafe or invalid OTA output filename: {name}")
    destination = DIST / "release" / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    write_archive(platform_name, destination, raw, checksums, delete_raw, helper, changed)
    print(f"built {destination} ({destination.stat().st_size // 1024} KB)")
    print(f"baseline={manifest['base_commit'] or 'none/full bootstrap'}; changed={len(file_info)}; deleted={len(deleted)}")
    return destination

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("platform", choices=("windows-x64", "linux-x64"))
    parser.add_argument("--base-archive", type=Path)
    parser.add_argument("--output-name", help="Optional OTA archive filename (for parallel baseline-specific packages).")
    parser.add_argument("--full", action="store_true", help="Build a standalone full OTA and ignore any incremental baseline.")
    args = parser.parse_args()
    if args.base_archive is None and not args.full:
        filename = f"fault-assistant-{args.platform}.zip" if args.platform == "windows-x64" else f"fault-assistant-{args.platform}.tar.gz"
        candidate = Path(os.environ.get("RUNNER_TEMP", ".")) / "ota-base" / filename
        args.base_archive = candidate if candidate.is_file() else None
    build(args.platform, args.base_archive, args.output_name, force_full=args.full)
