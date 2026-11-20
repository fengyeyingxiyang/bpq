import time

import pytest
from fastapi.testclient import TestClient

from app import main
from tests.test_extract import ABB_STYLE, SCHNEIDER_CN

H = {"Authorization": "Bearer test-token"}


@pytest.fixture()
def client():
    main._hits.clear()
    main._admin_fail.clear()
    with TestClient(main.app) as c:
        yield c
        for d in c.get("/api/admin/docs", headers=H).json():
            c.delete(f"/api/admin/docs/{d['id']}", headers=H)
        for e in c.get("/api/admin/entries", headers=H).json():
            c.delete(f"/api/admin/entries/{e['id']}", headers=H)
        main.candidates.pop(ids=[x["id"] for x in main.candidates.list()])


def make_manual(client, title, pages):
    r = client.post("/api/admin/docs", headers=H, data={"title": title, "kind": "manual", "text": "x", "auto_extract": "false"})
    assert r.status_code == 200, r.text
    doc_id = r.json()["doc"]["id"]
    main.store._pages[doc_id] = [{"page": p["page"], "file": "m.pdf", "text": p["text"]} for p in pages]
    main.store._reindex()
    return doc_id


def wait_job(client, jid):
    for _ in range(100):
        jobs = {j["id"]: j for j in client.get("/api/admin/import-jobs", headers=H).json()}
        if jobs[jid]["state"] != "running":
            return jobs[jid]
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_extract_review_accept_and_query_other_brand(client):
    doc = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule"}).json()["job"]
    job = wait_job(client, jid)
    assert job["state"] == "done", job
    cands = client.get(f"/api/admin/candidates?doc={doc}", headers=H).json()
    assert len(cands) == 7 and cands[0]["brand"] == "ABB" and cands[0]["series"] == "ACS580"
    # nothing is live before review
    assert not client.post("/api/diagnose", data={"code": "2310", "series": "ACS580"}).json()["entries"]
    # fix one entry, then accept all
    c0 = next(c for c in cands if c["code"] == "2310")
    r = client.put(f"/api/admin/candidates/{c0['id']}", headers=H, json={"name": "过电流（已核对）"})
    assert r.json()["name"] == "过电流（已核对）"
    res = client.post("/api/admin/candidates/accept", headers=H, json={"doc": doc}).json()
    assert res["added"] == 7 and not res["errors"], res
    j = client.post("/api/diagnose", data={"code": "2310", "series": "ACS580"}).json()
    e = j["entries"][0]
    assert e["origin"] == "auto" and e["brand"] == "ABB" and e["name"] == "过电流（已核对）" and "第1页" in e["source"]
    assert "未人工核对" in j["answer"]
    s = {x["id"]: x for x in client.get("/api/series").json()}
    assert s["ACS580"]["brand"] == "ABB" and s["ACS580"]["count"] == 7
    assert client.get(f"/api/admin/candidates?doc={doc}", headers=H).json() == []


def test_existing_manual_codes_are_skipped(client):
    doc = make_manual(client, "ATV320 编程手册", SCHNEIDER_CN)
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule", "series": "ATV320"}).json()["job"]
    assert wait_job(client, jid)["state"] == "done"
    res = client.post("/api/admin/candidates/accept", headers=H, json={"doc": doc}).json()
    assert res["skipped"] >= 5  # OCF, SCF1, OBF ... are already in the bundled ATV320 table
    # nothing already in the bundled table was duplicated as an auto entry
    assert not [e for e in main.kb.entries if e.series == "ATV320" and e.origin == "auto" and e.code in ("OCF", "SCF1", "OBF")]


def test_series_required_to_accept(client):
    doc = make_manual(client, "unknown manual", ABB_STYLE)
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule"}).json()["job"]
    assert wait_job(client, jid)["state"] == "done"
    res = client.post("/api/admin/candidates/accept", headers=H, json={"doc": doc}).json()
    assert res["added"] == 0 and res["errors"]
    res = client.post("/api/admin/candidates/accept", headers=H, json={"doc": doc, "series": "XYZ1", "brand": "测试牌"}).json()
    assert res["added"] == 7


def test_auto_accept_flag(client):
    doc = make_manual(client, "ABB ACS580 manual", ABB_STYLE)
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule", "auto_accept": "true"}).json()["job"]
    job = wait_job(client, jid)
    assert "已自动启用 7 条" in job["message"]
    assert client.post("/api/diagnose", data={"code": "3210"}).json()["entries"]


def test_llm_mode_drops_invented_codes(client, monkeypatch):
    doc = make_manual(client, "ABB ACS580 manual", ABB_STYLE)

    async def fake_chat(system, user, image=None, mime="image/jpeg", max_tokens=None):
        return ('{"entries":[{"code":"2310","name":"Overcurrent","cause":"Output current has exceeded internal fault limit.",'
                '"remedy":"Check motor load and motor cable.","reset":""},'
                '{"code":"9999","name":"Invented","cause":"nothing","remedy":"nothing","reset":""}]}')

    monkeypatch.setattr(main.llm, "chat", fake_chat)
    monkeypatch.setattr(type(main.llm), "enabled", property(lambda self: True))
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "llm"}).json()["job"]
    assert wait_job(client, jid)["state"] == "done"
    codes = [c["code"] for c in client.get(f"/api/admin/candidates?doc={doc}", headers=H).json()]
    assert codes == ["2310"]


def test_no_fault_table_gives_clear_error(client):
    doc = make_manual(client, "plain", [{"page": 1, "text": "Introduction only."}])
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule"}).json()["job"]
    job = wait_job(client, jid)
    assert job["state"] == "error" and "页码范围" in job["message"]


def test_extract_requires_admin(client):
    assert client.post("/api/admin/docs/x/extract", data={"mode": "rule"}).status_code == 401
    assert client.get("/api/admin/candidates").status_code == 401
