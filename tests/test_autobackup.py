import zipfile
from datetime import datetime, timedelta

import pytest

from app import main
from app.autobackup import AutoBackup, BackupError
from app.store import LocalStore
from tests.test_extract_api import H, client  # noqa: F401


@pytest.fixture
def ab(tmp_path):
    store = LocalStore(tmp_path)
    (tmp_path / "equipment.json").write_text('{"items": []}', encoding="utf-8")
    (tmp_path / "llm.json").write_text('{"api_key": "secret"}', encoding="utf-8")
    return AutoBackup(store, "build-1")


def test_run_makes_zip_without_secrets(ab):
    rec = ab.run("auto", datetime(2026, 11, 1, 3, 0, 0))
    assert rec["name"] == "auto-20261101-030000.zip"
    names = zipfile.ZipFile(ab.dir / rec["name"]).namelist()
    assert "equipment.json" in names and "llm.json" not in names and not any(n.startswith("_backups") for n in names)
    assert not list(ab.dir.glob("*.tmp"))


def test_prune_deletes_oldest_beyond_days_and_keeps_newest(ab):
    now = datetime(2026, 12, 1, 12, 0, 0)
    for d in (50, 40, 31, 29, 5):
        ab.run("auto", now - timedelta(days=d))
    gone = ab.prune(now)
    assert gone == ["auto-20261012-120000.zip", "auto-20261022-120000.zip", "auto-20261031-120000.zip"]  # oldest first
    assert len(ab.list()) == 2
    # everything is old: the newest one still stays
    gone = ab.prune(now + timedelta(days=400))
    assert len(ab.list()) == 1 and ab.list()[0]["name"] == "auto-20261126-120000.zip"


def test_tick_daily_once_and_upgrade_backup(ab):
    t = datetime(2026, 11, 10, 9, 0, 0)
    r1 = ab.tick(t)
    assert len(r1["made"]) == 1 and r1["made"][0].startswith("auto-")  # first start: daily only, no upgrade
    assert ab.tick(t + timedelta(hours=3))["made"] == []  # same day: nothing
    ab.version = "build-2"
    r3 = ab.tick(t + timedelta(hours=4))
    assert len(r3["made"]) == 1 and r3["made"][0].startswith("upgrade-")
    assert len(ab.tick(t + timedelta(days=1))["made"]) == 1  # next day


def test_disabled_makes_nothing_but_config_clamped(ab):
    ab.set_config(enabled=False)
    assert ab.tick(datetime(2026, 11, 10))["made"] == []
    with pytest.raises(BackupError):
        ab.set_config(days=3)
    assert ab.set_config(days=60)["days"] == 60 and ab.config()["enabled"] is False


def test_low_disk_refuses(ab, monkeypatch):
    import shutil
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": 1024})())
    with pytest.raises(BackupError, match="磁盘空间不足"):
        ab.run()
    assert not list(ab.dir.glob("*.zip"))


def test_path_rejects_traversal(ab):
    ab.run("auto", datetime(2026, 11, 1))
    for bad in ("../llm.json", "auto-x.zip", "before-restore-20261101-000000.zip"):
        with pytest.raises(KeyError):
            ab.path(bad)


def test_api_list_run_download_and_permission(client):
    main.equip.add({"tag": "AB1", "name": "备份测试设备"})  # so there is something to zip
    r = client.post("/api/admin/backups/run", headers=H)
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert items and r.json()["config"]["days"] >= 7
    name = items[0]["name"]
    d = client.get(f"/api/admin/backups/{name}", headers=H)
    assert d.status_code == 200 and zipfile.ZipFile(__import__("io").BytesIO(d.content)).namelist()
    assert client.get("/api/admin/backups").status_code == 401
    assert client.get("/api/admin/backups/nope.zip", headers=H).status_code == 404
    assert client.put("/api/admin/backups/config", headers=H, json={"days": 2}).status_code == 400
    assert client.put("/api/admin/backups/config", headers=H, json={"days": 45, "enabled": True}).json()["config"]["days"] == 45
    client.put("/api/admin/backups/config", headers=H, json={"days": 30})
    from app.accounts import required
    assert required("GET", "backups") == ("backup",) and required("POST", "backups/run") == ("backup",)


def test_an_automatic_backup_can_be_restored(client):
    main.equip.add({"tag": "AB2", "name": "备份测试设备"})
    items = client.post("/api/admin/backups/run", headers=H).json()["items"]
    data = client.get(f"/api/admin/backups/{items[0]['name']}", headers=H).content
    r = client.post("/api/admin/restore", headers=H, files={"file": ("auto.zip", data)})
    assert r.status_code == 200, r.text
