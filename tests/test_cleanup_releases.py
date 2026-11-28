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


def _artifact(artifact_id, name, size, created, branch="codex/menu-ota-v101", expired=False):
    return {"id": artifact_id, "name": name, "size_in_bytes": size, "created_at": created,
            "expired": expired, "workflow_run": {"head_branch": branch}}


def test_artifact_cleanup_keeps_newest_of_each_family_branch_and_platform():
    artifacts, i = [], 0
    families = (("bpq-ota-baseline", "linux-x64"), ("bpq-ota-baseline", "windows-x64"),
                ("fault-assistant", "linux-x64"), ("fault-assistant", "windows-x64"),
                ("fault-assistant-ota", "linux-x64"), ("fault-assistant-ota", "windows-x64"),
                ("fault-assistant-ota-full", "linux-x64"), ("fault-assistant-ota-full", "windows-x64"))
    for build, created in ((9, "2026-11-28T10:00:00Z"), (10, "2026-11-28T12:00:00Z")):
        for family, platform in families:
            i += 1
            artifacts.append(_artifact(i, f"{family}-{platform}-build-{build}", 40, created))
    selected, total = cleanup.artifact_cleanup_plan(artifacts, max_bytes=400, target_bytes=240)
    assert total == 640
    assert {a["id"] for a in selected} == set(range(1, 9))


def test_artifact_cleanup_preserves_latest_baseline_for_each_branch():
    artifacts = [
        _artifact(1, "bpq-ota-baseline-linux-x64-build-9", 40, "2026-11-28T10:00:00Z"),
        _artifact(2, "bpq-ota-baseline-linux-x64-build-10", 40, "2026-11-28T12:00:00Z"),
        _artifact(3, "bpq-ota-baseline-linux-x64-build-7", 40, "2026-11-28T09:00:00Z", branch="feature/other"),
        _artifact(4, "bpq-ota-baseline-linux-x64-build-8", 40, "2026-11-28T11:00:00Z", branch="feature/other"),
    ]
    selected, total = cleanup.artifact_cleanup_plan(artifacts, max_bytes=150, target_bytes=100)
    assert total == 160
    assert {a["id"] for a in selected} == {1, 3}


def test_artifact_cleanup_does_not_run_below_threshold_or_touch_unrelated_artifacts():
    artifacts = [
        _artifact(1, "bpq-ota-baseline-linux-x64-build-10", 100, "2026-11-28T12:00:00Z"),
        _artifact(2, "fault-assistant-linux-x64-build-10", 100, "2026-11-28T12:00:00Z"),
        _artifact(3, "unrelated-build-output", 999, "2026-11-28T12:00:00Z"),
        _artifact(4, "fault-assistant-linux-x64-build-10", 300, "2026-11-28T12:00:00Z", expired=True),
    ]
    selected, total = cleanup.artifact_cleanup_plan(artifacts, max_bytes=250, target_bytes=200)
    assert selected == []
    assert total == 200


def test_artifact_cleanup_rejects_invalid_thresholds():
    with pytest.raises(ValueError, match="limits"):
        cleanup.artifact_cleanup_plan([], max_bytes=100, target_bytes=100)
