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


def _extract_and_accept(client, doc):
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule"}).json()["job"]
    assert wait_job(client, jid)["state"] == "done"
    return client.post("/api/admin/candidates/accept", headers=H, json={"doc": doc}).json()


def test_clear_extracted_lets_a_bad_extraction_be_redone(client):
    doc = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    assert _extract_and_accept(client, doc)["added"] == 7
    # without clearing, adopted codes are skipped, so the old entries would stay
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule"}).json()["job"]
    wait_job(client, jid)
    assert client.post("/api/admin/candidates/accept", headers=H, json={"doc": doc}).json()["skipped"] == 7
    # clear pending + adopted entries of this manual only
    client.post("/api/admin/entries", headers=H, json={"series": "ACS580", "code": "MINE", "name": "手工录入"})
    res = client.post(f"/api/admin/docs/{doc}/clear-extracted", headers=H).json()
    assert res == {"candidates": 0, "entries": 7, "undo": True}
    left = client.get("/api/admin/entries", headers=H).json()
    assert [e["code"] for e in left] == ["MINE"]
    assert not client.post("/api/diagnose", data={"code": "2310", "series": "ACS580"}).json()["entries"]
    # and a fresh extraction can be adopted again
    assert _extract_and_accept(client, doc)["added"] == 7


def test_extract_with_clear_old_replaces_previous_results(client):
    doc = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    assert _extract_and_accept(client, doc)["added"] == 7
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule", "clear_old": "true"}).json()["job"]
    wait_job(client, jid)
    assert client.get("/api/admin/entries", headers=H).json() == []
    assert client.post("/api/admin/candidates/accept", headers=H, json={"doc": doc}).json()["added"] == 7


def test_delete_doc_drops_candidates_and_optionally_adopted_entries(client):
    doc = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule"}).json()["job"]
    wait_job(client, jid)
    assert client.get("/api/admin/candidates", headers=H).json()
    assert client.delete(f"/api/admin/docs/{doc}", headers=H).json()["candidates"] == 7
    assert client.get("/api/admin/candidates", headers=H).json() == []
    doc2 = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    assert _extract_and_accept(client, doc2)["added"] == 7
    assert client.delete(f"/api/admin/docs/{doc2}", headers=H).json()["entries"] == 0  # kept unless purge
    assert len(client.get("/api/admin/entries", headers=H).json()) == 7
    client.post("/api/admin/entries/purge-auto", headers=H)
    # entries adopted before doc_id was recorded are found by their source text
    doc3 = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    _extract_and_accept(client, doc3)
    for e in main.store._entries:
        e["doc_id"] = ""
    assert client.delete(f"/api/admin/docs/{doc3}?purge=true", headers=H).json()["entries"] == 7
    assert client.get("/api/admin/entries", headers=H).json() == []


def test_purge_auto_keeps_typed_entries(client):
    doc = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    _extract_and_accept(client, doc)
    client.post("/api/admin/entries", headers=H, json={"series": "ACS580", "code": "MINE", "name": "手工录入"})
    assert client.post("/api/admin/entries/purge-auto", headers=H).json() == {"entries": 7, "undo": True}
    assert [e["code"] for e in client.get("/api/admin/entries", headers=H).json()] == ["MINE"]


def test_editing_an_adopted_entry_keeps_brand_and_origin(client):
    doc = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    _extract_and_accept(client, doc)
    e = next(x for x in client.get("/api/admin/entries", headers=H).json() if x["code"] == "2310")
    r = client.put(f"/api/admin/entries/{e['id']}", headers=H, json={"series": e["series"], "code": e["code"], "name": "改过"})
    assert r.status_code == 200
    e2 = next(x for x in client.get("/api/admin/entries", headers=H).json() if x["id"] == e["id"])
    assert e2["brand"] == "ABB" and e2["auto"] is True and e2["doc_id"] == doc and "第1页" in e2["source"]
    brands = {s["id"]: s["brand"] for s in client.get("/api/series").json()}
    assert brands["ACS580"] == "ABB"


def test_new_series_gets_a_brand_group_in_the_dropdown(client):
    # typed in by hand without a brand: the brand is guessed from the model name, not dumped under "其他"
    client.post("/api/admin/entries", headers=H, json={"series": "VFD-EL", "code": "ocA", "name": "加速中过电流"})
    client.post("/api/admin/entries", headers=H, json={"series": "我的特殊机型", "code": "E1", "name": "x"})
    client.post("/api/admin/entries", headers=H, json={"series": "GD200A", "brand": "英威腾", "code": "OC1", "name": "x"})
    r = client.get("/api/series")
    assert r.headers["cache-control"] == "no-store"
    by = {s["id"]: s for s in r.json()}
    assert by["VFD-EL"]["brand"] == "台达" and by["VFD-EL"]["title"] == "台达 VFD-EL"
    assert by["GD200A"]["brand"] == "英威腾"
    assert by["我的特殊机型"]["brand"] == ""  # unknown stays in "其他"; the admin can type a brand


def test_guess_brand():
    from app.extract import guess_brand

    assert guess_brand("ACS580") == "ABB" and guess_brand("ATV320") == "施耐德" and guess_brand("FC-302") == "丹佛斯"
    assert guess_brand("Siemens") == "西门子" and guess_brand("") == "" and guess_brand("普通变频器") == ""


def test_diagnose_extracts_codes_from_notes_and_combines_symptom_matches(client):
    # The code field and the free-text symptom are independent evidence sources.
    a = client.post("/api/admin/entries", headers=H, json={
        "series": "TEST_DRIVE", "code": "T001", "name": "输入过电压",
        "cause": "电网电压过高", "remedy": "检查输入电源",
    })
    b = client.post("/api/admin/entries", headers=H, json={
        "series": "TEST_DRIVE", "code": "T002", "name": "输出过电流",
        "cause": "加速时间太短或负载惯量过大", "remedy": "检查机械负载",
    })
    assert a.status_code == 200 and b.status_code == 200

    # A code embedded in the user's description should be recognized even without the code field.
    from_note = client.post("/api/diagnose", data={"note": "设备显示 T001，应该怎么办？"}).json()
    assert "T001" in from_note["codes"]
    assert any(e["code"] == "T001" for e in from_note["entries"])

    # A symptom may reveal a second relevant entry even when another exact code was entered.
    combined = client.post("/api/diagnose", data={
        "code": "T001", "series": "TEST_DRIVE", "note": "启动时一加速就过流",
    }).json()
    assert {e["code"] for e in combined["entries"]} >= {"T001", "T002"}


def test_conversational_diagnosis_remembers_answers_and_submits_verified_repair(client, monkeypatch):
    entry = client.post("/api/admin/entries", headers=H, json={
        "series": "ATV320", "code": "T001", "name": "输入过电压",
        "cause": "输入电源电压过高或波动", "remedy": "检查输入电源和供电稳定性",
    })
    assert entry.status_code == 200, entry.text

    dev = main.equip.add({"tag": "TEST-P101", "name": "测试变频器", "series": "ATV320", "brand": "施耐德", "location": "测试区"})
    calls = []

    async def fake_chat(system, user, image=None, mime="image/jpeg", max_tokens=None):
        calls.append((system, user))
        return "本轮判断：需要结合启动条件进一步区分电源和负载因素。\\n已确认：设备系列为 ATV320。\\n下一步只确认一件事：空载启动是否正常？"

    monkeypatch.setattr(main.llm, "chat", fake_chat)
    monkeypatch.setattr(type(main.llm), "enabled", property(lambda self: True))

    session_id = ""
    try:
        first = client.post("/api/diagnose/chat", data={
            "code": "T001",
            "series": "ATV320",
            "equipment": dev["id"],
            "message": "启动时出现 T001，设备带负载运行一会儿就停机。",
        })
        assert first.status_code == 200, first.text
        one = first.json()
        session_id = one["session_id"]
        assert one["session_status"] == "active"
        assert len(one["messages"]) == 2
        assert one["equipment"]["tag"] == "TEST-P101"

        second = client.post("/api/diagnose/chat", data={
            "session_id": session_id,
            "message": "空载启动正常，带负载后输入电压会明显波动。",
        })
        assert second.status_code == 200, second.text
        two = second.json()
        assert two["session_id"] == session_id
        assert len(two["messages"]) == 4
        assert "conversation_history" in calls[-1][1]
        assert "空载启动正常" in calls[-1][1]
        assert "启动时出现 T001" in calls[-1][1]
        assert "TEST-P101" in calls[-1][1]

        # The same browser tab can recover this conversation after refreshing the page.
        resumed = client.get(f"/api/diagnose/chat/{session_id}")
        assert resumed.status_code == 200, resumed.text
        assert len(resumed.json()["messages"]) == 4
        assert resumed.json()["session_status"] == "active"

        repair = client.post("/api/cases", json={
            "session_id": session_id,
            "cause": "供电接触器触点烧蚀，负载增加时压降明显",
            "evidence": "空载线电压 400 V；带负载降至 318 V；更换接触器后复测稳定",
            "remedy": "更换接触器并复测带载运行正常",
            "reporter": "测试维修员",
        })
        assert repair.status_code == 200, repair.text
        saved = repair.json()
        assert saved["pending"] is True
        case = main.store.get_entry(saved["id"])
        assert case["case"] and case["pending"]
        assert "现场测量/核验" in case["cause"]
        assert "318 V" in case["cause"]
        assert main.diagnoses.get(session_id)["status"] == "resolved"
        completed = client.get(f"/api/diagnose/chat/{session_id}")
        assert completed.status_code == 200
        assert completed.json()["session_status"] == "resolved"
        assert completed.json()["repair"]["pending"] is True
        assert "318 V" in completed.json()["repair"]["evidence"]
        history = main.equip.history(dev["id"])
        assert any(row.get("case_id") == saved["id"] for row in history)

        # A completed session must not accept another diagnostic turn or a second repair submission.
        again = client.post("/api/diagnose/chat", data={"session_id": session_id, "message": "再问一下"})
        assert again.status_code == 409
        duplicate = client.post("/api/cases", json={"session_id": session_id, "cause": "原因", "remedy": "处理"})
        assert duplicate.status_code == 409
    finally:
        if session_id:
            main.diagnoses.delete(session_id)
        main.equip.delete(dev["id"])



def test_failed_repair_save_releases_session_for_retry(client, monkeypatch):
    from app.store import StoreError

    sid = main.diagnoses.create(code="TERR", series="ATV320", initial_note="测试维修登记")
    original = main.store.add_case

    def fail_once(data, review=True):
        raise StoreError("模拟磁盘写入失败")

    monkeypatch.setattr(main.store, "add_case", fail_once)
    failed = client.post("/api/cases", json={
        "session_id": sid, "cause": "测试确认的故障原因", "remedy": "更换故障部件",
    })
    assert failed.status_code == 400
    assert main.diagnoses.get(sid)["status"] == "active"

    monkeypatch.setattr(main.store, "add_case", original)
    retry = client.post("/api/cases", json={
        "session_id": sid, "cause": "测试确认的故障原因", "remedy": "更换故障部件",
    })
    assert retry.status_code == 200, retry.text
    assert main.diagnoses.get(sid)["status"] == "resolved"
    assert main.diagnoses.get(sid)["repair"]["case_id"] == retry.json()["id"]
    main.diagnoses.delete(sid)
