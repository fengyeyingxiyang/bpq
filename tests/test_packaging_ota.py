import importlib.util
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "packaging" / "make_ota.py"
_SPEC = importlib.util.spec_from_file_location("bpq_make_ota", _MODULE_PATH)
make_ota = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(make_ota)


def _write_bundle(root: Path, platform_name: str, commit: str, files: dict[str, bytes]):
    root.mkdir(parents=True, exist_ok=True)
    executable = "fault-assistant.exe" if platform_name == "windows-x64" else "fault-assistant"
    (root / executable).write_bytes(b"executable-" + commit.encode())
    info = root / "_internal" / "app" / "build_info.json"
    info.parent.mkdir(parents=True)
    info.write_text(json.dumps({
        "version": "V1.01", "build": commit, "commit": commit,
        "date": "2026-11-28", "ref": "test"
    }), encoding="utf-8")
    for name, raw in files.items():
        target = root / "_internal" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)


def _archive_bundle(root: Path, archive: Path, platform_name: str):
    prefix = f"fault-assistant-{platform_name}"
    if platform_name == "windows-x64":
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for item in root.rglob("*"):
                if item.is_file():
                    z.write(item, (Path(prefix) / item.relative_to(root)).as_posix())
    else:
        with tarfile.open(archive, "w:gz") as t:
            t.add(root, arcname=prefix)


@pytest.mark.parametrize("platform_name", ["windows-x64", "linux-x64"])
def test_builder_includes_only_changed_files_and_deletes(tmp_path, monkeypatch, platform_name):
    current = tmp_path / "current"
    base = tmp_path / "base"
    dist = tmp_path / "dist"
    (dist / "release").mkdir(parents=True)
    _write_bundle(base, platform_name, "base123", {
        "app/unchanged.py": b"same",
        "app/changed.py": b"old",
        "app/removed.py": b"remove-me",
    })
    _write_bundle(current, platform_name, "new1234", {
        "app/unchanged.py": b"same",
        "app/changed.py": b"new",
        "app/added.py": b"added",
    })
    baseline = tmp_path / ("baseline.zip" if platform_name == "windows-x64" else "baseline.tar.gz")
    _archive_bundle(base, baseline, platform_name)
    helper_name = "ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh"
    (tmp_path / helper_name).write_text("helper", encoding="utf-8")

    monkeypatch.setattr(make_ota, "ROOT", tmp_path)
    monkeypatch.setattr(make_ota, "BUNDLE", current)
    monkeypatch.setattr(make_ota, "DIST", dist)
    output = make_ota.build(platform_name, baseline)

    if platform_name == "windows-x64":
        with zipfile.ZipFile(output) as z:
            manifest = json.loads(z.read("manifest.json"))
            payload_names = {n[len("payload/"):] for n in z.namelist() if n.startswith("payload/")}
    else:
        with tarfile.open(output, "r:gz") as t:
            manifest = json.load(t.extractfile("manifest.json"))
            payload_names = {n[len("payload/"):] for n in t.getnames() if n.startswith("payload/")}
    assert manifest["full_update"] is False
    assert manifest["base_commit"] == "base123"
    assert set(manifest["files"]) == payload_names
    assert "_internal/app/changed.py" in payload_names
    assert "_internal/app/added.py" in payload_names
    assert "_internal/app/unchanged.py" not in payload_names
    assert "_internal/app/removed.py" in manifest["deletes"]


def test_builder_falls_back_to_full_bootstrap_for_old_onefile_baseline(tmp_path, monkeypatch):
    current = tmp_path / "current"
    current.mkdir()
    (current / "fault-assistant.exe").write_bytes(b"executable")
    (current / "_internal" / "app").mkdir(parents=True)
    (current / "_internal" / "app" / "build_info.json").write_text(
        json.dumps({"version": "V1.01", "commit": "new1234"}), encoding="utf-8"
    )
    old = tmp_path / "old"
    old.mkdir()
    (old / "fault-assistant.exe").write_bytes(b"old-onefile")
    baseline = tmp_path / "old.zip"
    with zipfile.ZipFile(baseline, "w") as z:
        z.write(old / "fault-assistant.exe", "fault-assistant-windows-x64/fault-assistant.exe")
    (tmp_path / "ota_apply.ps1").write_text("helper", encoding="utf-8")
    dist = tmp_path / "dist"
    (dist / "release").mkdir(parents=True)
    monkeypatch.setattr(make_ota, "ROOT", tmp_path)
    monkeypatch.setattr(make_ota, "BUNDLE", current)
    monkeypatch.setattr(make_ota, "DIST", dist)
    output = make_ota.build("windows-x64", baseline)
    with zipfile.ZipFile(output) as z:
        manifest = json.loads(z.read("manifest.json"))
    assert manifest["full_update"] is True
    assert manifest["base_commit"] == ""
    assert "fault-assistant.exe" in manifest["files"]


def test_previous_release_selection_uses_newest_release_not_api_list_order():
    downloader_path = Path(__file__).resolve().parents[1] / "packaging" / "download_previous_release.py"
    spec = importlib.util.spec_from_file_location("bpq_download_previous_release", downloader_path)
    downloader = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(downloader)

    filename = "fault-assistant-windows-x64.zip"
    releases = [
        {"tag_name": "build-3", "created_at": "2026-11-28T01:00:00Z", "assets": [{"name": filename}]},
        {"tag_name": "build-16", "created_at": "2026-11-28T07:00:00Z", "assets": [{"name": filename}]},
        {"tag_name": "build-92", "created_at": "2026-11-28T09:00:00Z", "assets": [{"name": filename}]},
        {"tag_name": "build-93", "created_at": "2026-11-28T10:00:00Z", "assets": [{"name": filename}]},
        {"tag_name": "draft-newer", "draft": True, "created_at": "2026-11-28T11:00:00Z", "assets": [{"name": filename}]},
    ]

    previous = downloader.select_previous_release(releases, "build-93", filename)
    assert previous["tag_name"] == "build-92"
