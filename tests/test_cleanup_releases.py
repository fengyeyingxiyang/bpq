import importlib.util
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "packaging" / "cleanup_releases.py"
SPEC = importlib.util.spec_from_file_location("bpq_cleanup_releases", MODULE_PATH)
cleanup = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(cleanup)


def test_cleanup_plan_preserves_build123_and_selects_old_releases_and_asset():
    releases = [
        {"id": 1, "tag_name": "build-120", "assets": []},
        {"id": 2, "tag_name": "build-123", "assets": [
            {"id": 3, "name": "fault-assistant-windows-x64.zip"},
            {"id": 4, "name": cleanup.OBSOLETE_ASSET},
        ]},
        {"id": 5, "tag_name": "v1.0.0", "assets": []},
    ]
    kept, removed, assets = cleanup.cleanup_plan(releases)
    assert kept["tag_name"] == "build-123"
    assert [r["tag_name"] for r in removed] == ["build-120", "v1.0.0"]
    assert [a["id"] for a in assets] == [4]


def test_cleanup_refuses_to_delete_without_protected_release():
    with pytest.raises(RuntimeError, match="protected release"):
        cleanup.cleanup_plan([{"id": 1, "tag_name": "build-122"}])
