import shutil
from pathlib import Path

import pytest

from app import main
from tests.test_extract_api import H, client  # noqa: F401


@pytest.fixture(autouse=True)
def _clean_equipment():
    for n in ("equipment.json", "equipment_log.json", "events.jsonl", "events.old.jsonl"):
        (Path(main.settings.local_dir) / n).unlink(missing_ok=True)
    main.equip.reload()
    shutil.rmtree(main.snaps.dir, ignore_errors=True)


def _dev(client, tag="P-101", **kw):
    r = client.post("/api/admin/equipment", headers=H, json={"tag": tag, "name": "一号泵", "series": "ATV320", "location": "泵房", **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_device_crud_and_unique_tag(client):
    d = _dev(client, power_kw=11)
    assert client.post("/api/admin/equipment", headers=H, json={"tag": "p 101"}).status_code == 400  # same tag ignoring case/space
    assert client.post("/api/admin/equipment", headers=H, json={"tag": ""}).status_code == 400
    assert client.put(f"/api/admin/equipment/{d['id']}", headers=H, json={"tag": "P-101", "name": "改名", "notes": "备注"}).json()["name"] == "改名"
    pub = client.get("/api/equipment").json()
    assert pub[0]["tag"] == "P-101" and "notes" not in pub[0]  # the public list leaks no notes
    assert client.get("/api/admin/equipment").status_code == 401
    assert client.delete(f"/api/admin/equipment/{d['id']}", headers=H).status_code == 200
    assert client.get("/api/equipment").json() == []


def test_diagnose_with_device_uses_its_series_and_shows_history(client):
    main.store.add_entry({"series": "ATV320", "code": "OCF", "name": "过流", "cause": "c", "remedy": "r"})
    main._refresh_entries()
    d = _dev(client)
    client.post(f"/api/admin/equipment/{d['id']}/history", headers=H, json={"code": "OCF", "cause": "电机进水", "remedy": "烘干", "reporter": "老王"})
    r = client.post("/api/diagnose", data={"code": "OCF", "equipment": d["id"]}).json()
    assert r["series"] == "ATV320"  # no series chosen: taken from the device
    assert r["equipment"]["tag"] == "P-101" and r["equipment"]["recent"][0]["cause"] == "电机进水"
    assert client.post("/api/diagnose", data={"code": "OCF", "equipment": "nope"}).json()["equipment"] is None


def test_case_on_device_goes_to_history_only_after_approval(client):
    d = _dev(client)
    cid = client.post("/api/cases", json={"series": "ATV320", "code": "OCF", "cause": "接线松", "remedy": "紧固", "equipment": d["id"]}).json()["id"]
    hist = client.get(f"/api/admin/equipment/{d['id']}/history", headers=H).json()
    assert len(hist) == 1 and hist[0]["pending"] is True and hist[0]["case_id"] == cid
    assert client.post("/api/diagnose", data={"code": "OCF", "equipment": d["id"]}).json()["equipment"]["recent"] == []
    client.post(f"/api/admin/entries/{cid}/approve", headers=H)
    assert client.post("/api/diagnose", data={"code": "OCF", "equipment": d["id"]}).json()["equipment"]["recent"][0]["cause"] == "接线松"
    # rejecting (deleting) a case hides its history line
    cid2 = client.post("/api/cases", json={"series": "ATV320", "code": "OCF", "cause": "胡写的", "equipment": d["id"]}).json()["id"]
    client.delete(f"/api/admin/entries/{cid2}", headers=H)
    assert all(r["cause"] != "胡写的" for r in client.post("/api/diagnose", data={"code": "OCF", "equipment": d["id"]}).json()["equipment"]["recent"])


def test_delete_device_removes_history_and_series_merge_follows(client):
    d = _dev(client, tag="M-1")
    client.post(f"/api/admin/equipment/{d['id']}/history", headers=H, json={"cause": "x"})
    assert client.post(f"/api/admin/equipment/{d['id']}/history", headers=H, json={}).status_code == 400
    assert client.post("/api/admin/equipment/zzz/history", headers=H, json={"cause": "x"}).status_code == 404
    client.delete(f"/api/admin/equipment/{d['id']}", headers=H)
    assert main.equip.history() == []


def test_device_csv_import(client):
    csv_text = "﻿位号,名称,系列,品牌,功率kW,位置,备注\nP-1,一号泵,ATV320,施耐德,7.5,泵房,\nP-2,二号泵,,,11,泵房,\nP-1,重复,,,,,\n,缺位号,,,,,\n"
    r = client.post("/api/admin/equipment/import-csv", headers=H, files={"file": ("e.csv", csv_text.encode("utf-8"))}).json()
    assert r["added"] == 2 and r["skipped"] == 1
    devs = {x["tag"]: x for x in client.get("/api/admin/equipment", headers=H).json()}
    assert devs["P-1"]["power_kw"] == 7.5 and devs["P-2"]["location"] == "泵房"


def test_stats_numbers():
    import time

    from app import stats
    now = time.time()
    day = 86400
    ev = [{"ts": int(now - 1 * day), "k": "query", "code": "OCF", "series": "ATV320", "eq": "P-1", "ok": True},
          {"ts": int(now - 1 * day), "k": "query", "code": "OCF", "series": "ATV320", "eq": "", "ok": True},
          {"ts": int(now - 2 * day), "k": "query", "code": "ZZ", "series": "", "eq": "", "ok": False},
          {"ts": int(now - 3 * day), "k": "case", "code": "OCF", "series": "ATV320", "eq": "P-1"},
          {"ts": int(now - 400 * day), "k": "query", "code": "OLD", "series": "", "eq": "", "ok": True}]
    devices = [{"id": "d1", "tag": "P-1"}, {"id": "d2", "tag": "P-2"}]
    log = [{"id": "a", "eq": "d1", "ts": int(now - 5 * day), "code": "OCF", "cause": "进水"}, {"id": "b", "eq": "d1", "ts": int(now - 2 * day), "code": "ocf", "cause": "进水"},
           {"id": "c", "eq": "d2", "ts": int(now - 2 * day), "code": "OCF", "cause": ""}]
    s = stats.build(ev, log, devices, [{"case": True, "pending": True}, {"case": True}], days=30, now=now)
    assert s["totals"]["queries"] == 3 and s["totals"]["misses"] == 1 and s["totals"]["miss_rate"] == 33.3
    assert s["totals"]["cases"] == 1 and s["totals"]["cases_total"] == 2 and s["totals"]["cases_pending"] == 1
    assert s["top_codes"][0] == {"name": "OCF", "n": 2} and all(c["name"] != "OLD" for c in s["top_codes"])
    assert s["top_devices"][0] == {"name": "P-1", "n": 2, "queries": 1}
    assert s["repeats"][0]["tag"] == "P-1" and s["repeats"][0]["n"] == 2 and s["repeats"][0]["causes"] == ["进水"]
    assert sum(d["queries"] for d in s["per_day"]) == 3 and len(s["per_day"]) == 30


def test_stats_endpoint_needs_admin_and_works(client):
    assert client.get("/api/admin/stats").status_code == 401
    client.post("/api/diagnose", data={"code": "STATQ1"})
    s = client.get("/api/admin/stats?days=7", headers=H).json()
    assert s["totals"]["queries"] >= 1 and len(s["per_day"]) == 7
