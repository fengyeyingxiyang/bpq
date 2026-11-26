import json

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
    assert version.info()["version"] == "dev" and version.label() == "dev"
    version.info.cache_clear()


def test_reads_build_info(monkeypatch, tmp_path):
    _use(monkeypatch, tmp_path, json.dumps({"build": "45", "commit": "abc1234", "date": "2026-11-25"}))
    assert version.info()["version"] == "build-45"
    assert version.label() == "build-45（abc1234, 2026-11-25）"
    _use(monkeypatch, tmp_path, json.dumps({"version": "v1.2.0", "build": "50"}))
    assert version.info()["version"] == "v1.2.0"
    _use(monkeypatch, tmp_path, "not json")
    assert version.info()["version"] == "dev"
    _use(monkeypatch, tmp_path, "[1]")
    assert version.info()["version"] == "dev"
    version.info.cache_clear()


def test_health_reports_version(client):
    h = client.get("/api/health").json()
    assert h["version"] and h["version_label"]
