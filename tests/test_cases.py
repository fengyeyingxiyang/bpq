from app import main
from tests.test_extract_api import H, client  # noqa: F401


def _mk(client, series, code, **kw):
    return client.post("/api/admin/entries", headers=H, json={"series": series, "code": code, "name": "手册名", "cause": "手册原因", "remedy": "手册办法", **kw}).json()


def test_case_ranks_first_and_confirmations_count(client):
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
