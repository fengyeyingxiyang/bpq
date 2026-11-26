from app import main, routes_cases
from tests.test_extract_api import H, client  # noqa: F401


def _mk(client, series, code, **kw):
    return client.post("/api/admin/entries", headers=H, json={"series": series, "code": code, "name": "手册名", "cause": "手册原因", "remedy": "手册办法", **kw}).json()


def test_case_ranks_first_and_confirmations_count(client, monkeypatch):
    monkeypatch.setattr(main.settings, "case_review", False)
    _mk(client, "CASEX", "OC1")
    r = client.post("/api/cases", json={"series": "CASEX", "code": "OC1", "cause": "电机进水", "remedy": "烘干换密封圈", "reporter": "老王"})
    assert r.status_code == 200 and r.json()["new"] is True
    cid = r.json()["id"]
    d = client.post("/api/diagnose", data={"code": "OC1", "series": "CASEX"}).json()
    assert d["entries"][0]["origin"] == "case" and d["entries"][0]["reporter"] == "老王"
    assert d["entries"][0]["name"] == "手册名"  # name is taken from the manual entry
    assert "本厂现场案例" in d["answer"]
    # same cause again = a confirmation, not a duplicate
    again = client.post("/api/cases", json={"series": "casex", "code": "oc1", "cause": "电机进水", "remedy": "烘干换密封圈"}).json()
    assert again["new"] is False and again["hits"] == 1
    assert client.post(f"/api/cases/{cid}/confirm").json()["hits"] == 2
    # a case with more confirmations ranks above another
    client.post("/api/cases", json={"series": "CASEX", "code": "OC1", "cause": "别的原因", "remedy": "别的办法"})
    d = client.post("/api/diagnose", data={"code": "OC1", "series": "CASEX"}).json()
    assert [e["origin"] for e in d["entries"][:3]] == ["case", "case", "local"]
    assert d["entries"][0]["hits"] == 2


def test_case_needs_content_and_can_be_switched_off(client, monkeypatch):
    assert client.post("/api/cases", json={"series": "S", "code": "C1", "cause": "", "remedy": ""}).status_code == 400
    monkeypatch.setattr(main.settings, "cases_enabled", False)
    assert client.post("/api/cases", json={"series": "S", "code": "C1", "cause": "有原因"}).status_code == 403
    assert client.get("/api/health").json()["cases"] is False


def test_series_merge_and_brand(client):
    main.store.add_entry({"series": "ACS 580X", "code": "F1", "name": "n"})  # bypasses the admin form, which would already merge these
    main.store.add_entry({"series": "ACS580X", "code": "F2", "name": "n"})
    main._refresh_entries()
    ser = {s["id"] for s in client.get("/api/series").json()}
    assert {"ACS 580X", "ACS580X"} <= ser or len(ser & {"ACS 580X", "ACS580X"}) >= 1
    r = client.post("/api/admin/series/merge", headers=H, json={"src": "ACS 580X", "dst": "ACS580X"})
    assert r.status_code == 200, r.text
    ids = [s["id"] for s in client.get("/api/series").json()]
    assert "ACS 580X" not in ids and "ACS580X" in ids
    assert client.post("/api/admin/series/brand", headers=H, json={"series": "ACS580X", "brand": "ABB"}).json()["entries"] == 2
    row = next(s for s in client.get("/api/series").json() if s["id"] == "ACS580X")
    assert row["brand"] == "ABB" and row["count"] == 2
    assert client.post("/api/admin/series/merge", headers=H, json={"src": "NOPE", "dst": "ACS580X"}).status_code == 400
    assert client.post("/api/admin/series/merge", headers=H, json={"src": "ACS580X", "dst": "ACS580X"}).status_code == 400


def test_edit_plan_templates_and_expert_families(client):
    import json
    import os
    for name in ("plans", "expert"):
        got = client.get(f"/api/admin/{name}", headers=H).json()
        assert got["custom"] is False and json.loads(got["text"])
    try:
        # plan templates: a bad edit is refused and changes nothing
        doc = json.loads(client.get("/api/admin/plans", headers=H).json()["text"])
        assert client.put("/api/admin/plans", headers=H, json={"text": "{bad"}).status_code == 400
        assert client.put("/api/admin/plans", headers=H, json={"text": json.dumps({"plans": [{"id": "x"}]})}).status_code == 400
        doc["plans"].append({"id": "my_cooling", "title": "冷却塔风机改造", "category": "风机", "summary": "冷却塔风机变频改造。", "keywords": ["冷却塔风机", "冷却塔"],
                             "confirm": ["电机功率"], "sections": [{"title": "方案思路", "items": ["先测电机绝缘"]}], "safety": ["先停电"]})
        assert client.put("/api/admin/plans", headers=H, json={"text": json.dumps(doc, ensure_ascii=False)}).status_code == 200
        r = client.post("/api/plan", data={"need": "我想改造冷却塔风机用变频控制"}).json()
        assert any(p["id"] == "my_cooling" for p in r["plans"])
        assert client.get("/api/admin/plans", headers=H).json()["custom"] is True
        # expert families
        fam = json.loads(client.get("/api/admin/expert", headers=H).json()["text"])
        fam["symptoms"].append({"keywords": ["冷却塔皮带响"], "families": ["不存在"]})
        assert client.put("/api/admin/expert", headers=H, json={"text": json.dumps(fam, ensure_ascii=False)}).status_code == 400
        fam["symptoms"].pop()
        fam["families"][0]["field"] = (fam["families"][0].get("field") or []) + ["本厂经验：先看冷却水"]
        assert client.put("/api/admin/expert", headers=H, json={"text": json.dumps(fam, ensure_ascii=False)}).status_code == 200
        assert "本厂经验：先看冷却水" in main.expert.families[fam["families"][0]["id"]]["field"]
    finally:
        for name in ("plans", "expert"):
            client.delete(f"/api/admin/{name}", headers=H)
    assert not any(p == "my_cooling" for p in main.plans.plans)
    V = {"Authorization": "Bearer nope"}
    assert client.put("/api/admin/plans", headers=V, json={"text": "{}"}).status_code == 401


def test_pwa_and_tools_files_are_served(client):
    for path, ctype in (("/tools.html", "text/html"), ("/calc.js", "javascript"), ("/manifest.json", "json"), ("/sw.js", "javascript"), ("/icon-192.png", "image/png"), ("/icon-512.png", "image/png")):
        r = client.get(path)
        assert r.status_code == 200 and ctype in r.headers["content-type"], path
    assert "/tools.html" in client.get("/").text and "manifest.json" in client.get("/").text


def test_cases_wait_for_admin_approval(client):
    _mk(client, "REVX", "E9")
    r = client.post("/api/cases", json={"series": "REVX", "code": "E9", "cause": "继电器粘连", "remedy": "更换继电器", "reporter": "小李"}).json()
    assert r["pending"] is True
    # not visible, and cannot be confirmed, until approved
    d = client.post("/api/diagnose", data={"code": "E9", "series": "REVX"}).json()
    assert all(e["origin"] != "case" for e in d["entries"]) and "继电器粘连" not in d["answer"]
    assert client.post(f"/api/cases/{r['id']}/confirm").status_code == 404
    listed = [e for e in client.get("/api/admin/entries", headers=H).json() if e["id"] == r["id"]]
    assert listed and listed[0]["pending"] is True
    # an admin edit keeps it pending; approval publishes it
    client.put(f"/api/admin/entries/{r['id']}", headers=H, json={"series": "REVX", "code": "E9", "name": "n", "cause": "继电器触点粘连", "remedy": "更换继电器"})
    assert next(e for e in client.get("/api/admin/entries", headers=H).json() if e["id"] == r["id"])["pending"] is True
    assert client.post(f"/api/admin/entries/{r['id']}/approve", headers=H).status_code == 200
    d = client.post("/api/diagnose", data={"code": "E9", "series": "REVX"}).json()
    assert d["entries"][0]["origin"] == "case" and "触点粘连" in d["entries"][0]["cause"]
    assert client.post(f"/api/cases/{r['id']}/confirm").json()["hits"] == 1
    assert client.post("/api/admin/entries/nope/approve", headers=H).status_code == 404


def test_misses_are_logged_and_can_be_dismissed(client):
    import shutil
    shutil.rmtree(main.usage.path.parent / "usage.json", ignore_errors=True)
    main.usage.path.unlink(missing_ok=True)
    client.post("/api/diagnose", data={"code": "ZZ999Q"})
    client.post("/api/diagnose", data={"code": "ZZ999Q"})
    client.post("/api/diagnose", data={"code": "2310", "series": "ATV320"})
    rep = client.get("/api/admin/usage", headers=H).json()
    m = next(x for x in rep["misses"] if "ZZ999Q" in x["codes"] or "zz999q" in [c.lower() for c in x["codes"]])
    assert m["n"] == 2
    assert client.post("/api/admin/usage/dismiss", headers=H, json={"key": m["key"]}).status_code == 200
    assert not any(x["key"] == m["key"] for x in client.get("/api/admin/usage", headers=H).json()["misses"])
    assert client.get("/api/admin/usage").status_code == 401


def test_pending_cases_are_capped(client, monkeypatch):
    monkeypatch.setattr(routes_cases, "MAX_PENDING_CASES", 2)
    monkeypatch.setattr(main.settings, "rate_limit_per_min", 0)
    codes = ["CAP1", "CAP2", "CAP3"]
    got = [client.post("/api/cases", json={"series": "CAPS", "code": c, "cause": "原因xx"}).status_code for c in codes]
    pend = sum(1 for e in client.get("/api/admin/entries", headers=H).json() if e.get("pending"))
    assert 429 in got and pend >= 2


def test_csv_export_and_import_roundtrip(client):
    csv_text = "﻿系列,品牌,故障代码,故障名称,可能原因,处理办法,复位方式\nCSVX 1,台达,E01,过流,负载过大,检查负载,auto\ncsvx1,,E02,欠压,电源低,查电源,bogus\n,,E03,缺系列,,,\nCSVX 1,台达,E01,过流,负载过大,检查负载,auto\n"
    r = client.post("/api/admin/entries/import-csv", headers=H, files={"file": ("a.csv", csv_text.encode("utf-8"))}).json()
    assert r["added"] == 2 and r["skipped"] == 1 and r["error_count"] == 1
    ids = {e["series"] for e in client.get("/api/admin/entries", headers=H).json() if e["code"] in ("E01", "E02") and "CSV 导入" in e.get("source", "")}
    assert len(ids) == 1  # "CSVX 1" and "csvx1" are the same series
    out = client.get("/api/admin/entries.csv", headers=H)
    assert out.content.startswith(b"\xef\xbb\xbf") and "E02" in out.text and "欠压" in out.text
    # gbk files (older Excel) are read too
    gbk = "系列,故障代码,故障名称\nGBKX,G1,过热\n".encode("gb18030")
    assert client.post("/api/admin/entries/import-csv", headers=H, files={"file": ("g.csv", gbk)}).json()["added"] == 1
    assert client.post("/api/admin/entries/import-csv", headers=H, files={"file": ("n.csv", "a,b\n1,2\n".encode())}).status_code == 400
