from __future__ import annotations

import importlib.util
import json
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("bpq_make_release", ROOT / "packaging" / "make_release.py")
assert SPEC and SPEC.loader
make_release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(make_release)


@pytest.mark.parametrize("platform_name", ["windows-x64", "linux-x64"])
def test_release_only_contains_current_platform_scripts_and_no_root_txt_docs(tmp_path, monkeypatch, platform_name):
    bundle = tmp_path / "dist" / "fault-assistant"
    bundle.mkdir(parents=True)
    executable = "fault-assistant.exe" if platform_name == "windows-x64" else "fault-assistant"
    (bundle / executable).write_bytes(b"test executable")
    (bundle / "_internal" / "app").mkdir(parents=True)
    (bundle / "_internal" / "app" / "build_info.json").write_text(
        json.dumps({"version": "V1.20", "build": "20", "commit": "abcdef0", "date": "2026-11-28"}),
        encoding="utf-8",
    )
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "catalog.psv").write_text("row\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("ADMIN_TOKEN=\n", encoding="utf-8")
    for name in ("upgrade.ps1", "upgrade.sh", "ota_apply.ps1", "ota_apply.sh"):
        (tmp_path / name).write_text("# test helper\n", encoding="utf-8")

    monkeypatch.setattr(make_release, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["make_release.py", platform_name])
    make_release.main()

    folder = tmp_path / "dist" / "release" / f"fault-assistant-{platform_name}"
    expected = {"upgrade.ps1", "ota_apply.ps1"} if platform_name == "windows-x64" else {"upgrade.sh", "ota_apply.sh"}
    unexpected = {"upgrade.sh", "ota_apply.sh"} if platform_name == "windows-x64" else {"upgrade.ps1", "ota_apply.ps1"}
    assert expected <= {p.name for p in folder.iterdir()}
    assert not any((folder / name).exists() for name in unexpected)
    assert not (folder / "使用说明.txt").exists()
    assert not (folder / "版本.txt").exists()
    assert (folder / ".env.example").is_file()

    archive = next((tmp_path / "dist" / "release").glob(f"fault-assistant-{platform_name}.*"))
    if platform_name == "windows-x64":
        with zipfile.ZipFile(archive) as z:
            members = set(z.namelist())
    else:
        with tarfile.open(archive, "r:gz") as t:
            members = set(t.getnames())
    assert any(name.endswith("/" + item) for name in members for item in expected)
    assert not any(name.endswith("/" + item) for name in members for item in unexpected)
