from __future__ import annotations

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "bpq_download_previous_release", ROOT / "packaging" / "download_previous_release.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _release(tag: str, published_at: str) -> dict:
    return {
        "tag_name": tag,
        "published_at": published_at,
        "draft": False,
        "assets": [{"name": "fault-assistant-windows-x64.zip"}],
    }


def test_previous_release_can_pin_a_legacy_compatibility_baseline():
    releases = [
        _release("build-111", "2026-11-28T10:25:00Z"),
        _release("build-106", "2026-11-28T10:10:00Z"),
        _release("build-99", "2026-11-28T09:47:00Z"),
    ]
    selected = MODULE.select_previous_release(
        releases,
        current="build-112",
        filename="fault-assistant-windows-x64.zip",
        baseline_tag="build-106",
    )
    assert selected is not None
    assert selected["tag_name"] == "build-106"


def test_previous_release_fails_closed_when_pinned_baseline_is_missing():
    releases = [_release("build-111", "2026-11-28T10:25:00Z")]
    selected = MODULE.select_previous_release(
        releases,
        current="build-112",
        filename="fault-assistant-windows-x64.zip",
        baseline_tag="build-106",
    )
    assert selected is None


def test_previous_release_defaults_to_newest_full_installer():
    releases = [
        _release("build-106", "2026-11-28T10:10:00Z"),
        _release("build-111", "2026-11-28T10:25:00Z"),
    ]
    selected = MODULE.select_previous_release(
        releases,
        current="build-112",
        filename="fault-assistant-windows-x64.zip",
    )
    assert selected is not None
    assert selected["tag_name"] == "build-111"
