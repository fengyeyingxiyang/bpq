import json
import pytest

from app import main, version
from tests.test_extract_api import client  # noqa: F401


def _use(monkeypatch, tmp_path, data):
    p = tmp_path / "build_info.json"
    if data is not None:
        p.write_text(data, encoding="utf-8")
    monkeypatch.setattr(version, "PATH", p)
    version.info.cache_clear()


def test_dev_when_no_file(monkeypatch, tmp_path):
    _use(monkeypatch, tmp_path, None)
    assert version.info()["version"] == "V1.01" and version.label() == "V1.01"
    version.info.cache_clear()


def test_next_patch_version_advances_from_successful_state():
    assert version.next_patch_version("V1.02") == "V1.03"
    assert version.next_patch_version("v1.2") == "V1.03"
    assert version.next_patch_version("V2.07") == "V2.08"
    with pytest.raises(ValueError):
        version.next_patch_version("invalid")


def test_reads_build_info(monkeypatch, tmp_path):
    _use(monkeypatch, tmp_path, json.dumps({"build": "45", "commit": "abc1234", "date": "2026-11-25"}))
    assert version.info()["version"] == "V1.01"
    assert version.label() == "V1.01"
    # Build identity remains available internally for OTA baseline validation.
    assert version.info()["commit"] == "abc1234"
    assert version.info()["date"] == "2026-11-25"
    _use(monkeypatch, tmp_path, json.dumps({"version": "v1.2.0", "build": "50"}))
    assert version.info()["version"] == "V1.02"
    _use(monkeypatch, tmp_path, "not json")
    assert version.info()["version"] == "V1.01"
    _use(monkeypatch, tmp_path, "[1]")
    assert version.info()["version"] == "V1.01"
    version.info.cache_clear()


def test_health_reports_version(client):
    h = client.get("/api/health").json()
    assert h["version"] and h["version_label"]
    assert "build" in h and "commit" in h and "date" in h
