from pathlib import Path

import pytest

from app import accounts as acc
from app import main
from tests.test_extract_api import H, client  # noqa: F401


@pytest.fixture(autouse=True)
def _clean():
    def wipe():
        for n in ("accounts.json", "equipment.json", "equipment_log.json"):
            (Path(main.settings.local_dir) / n).unlink(missing_ok=True)
        main.accounts.reload()
        main.equip.reload()

    wipe()
    yield
    wipe()  # a leftover account would count as "admin is set up" in the tests that check the disabled state


def make(client, name, perms):
    r = client.post("/api/admin/accounts", headers=H, json={"name": name, "perms": perms})
    assert r.status_code == 200, r.text
    return r.json()["account"], {"Authorization": "Bearer " + r.json()["token"]}


def test_rules_table():
    R = acc.required
    assert R("GET", "/entries") is None and R("GET", "/stats") is None
    assert R("GET", "/export") == ("backup",) and R("GET", "/llm") == ("settings",) and R("GET", "/audit") == ("audit",)
    assert R("GET", "/accounts") == "*" and R("POST", "/accounts") == "*" and R("DELETE", "/accounts/ab") == "*"
    assert R("POST", "/entries/ab/approve") == ("approve_cases",)
    assert R("PUT", "/entries/ab", entry_is_case=True) == ("approve_cases", "edit_entries")
    assert R("DELETE", "/entries/ab") == ("edit_entries",)
    assert R("POST", "/entries") == ("edit_entries",) and R("POST", "/entries/import-csv") == ("edit_entries",)
    assert R("POST", "/docs/x/extract") == ("manuals",) and R("POST", "/candidates/accept") == ("manuals",)
    assert R("POST", "/equipment/x/history") == ("equipment",) and R("PUT", "/plans") == ("knowledge",)
    assert R("PUT", "/notify") == ("settings",) and R("POST", "/restore") == ("backup",)
    assert R("POST", "/something-new") == "*"  # anything not listed stays admin-only
    assert acc.allowed({"*"}, "*") and not acc.allowed({"manuals"}, "*") and acc.allowed({"manuals"}, ("edit_entries", "manuals"))


def test_approver_can_approve_cases_but_nothing_else(client):
    client.post("/api/admin/entries", headers=H, json={"series": "ACCX", "code": "E1", "name": "n", "cause": "c", "remedy": "r"})
    client.post("/api/cases", json={"series": "ACCX", "code": "E1", "cause": "接线松动", "remedy": "紧固"})
    case = next(e for e in client.get("/api/admin/entries", headers=H).json() if e.get("case") and e["series"] == "ACCX")
    assert case["pending"] is True
    _, T = make(client, "李审核", ["approve_cases"])
    ping = client.get("/api/admin/ping", headers=T).json()
    assert ping["who"] == "李审核" and ping["role"] == "member" and ping["perms"] == ["approve_cases"]
    # may edit the wording of a case and approve it ...
    assert client.put(f"/api/admin/entries/{case['id']}", headers=T, json={"series": "ACCX", "code": "E1", "name": "n", "cause": "接线松动（已核实）", "remedy": "紧固"}).status_code == 200
    assert client.post(f"/api/admin/entries/{case['id']}/approve", headers=T).status_code == 200
    # ... but not touch manual entries or anything else
    manual = next(e for e in client.get("/api/admin/entries", headers=H).json() if not e.get("case") and e["series"] == "ACCX")
    assert client.put(f"/api/admin/entries/{manual['id']}", headers=T, json={"series": "ACCX", "code": "E1", "name": "x"}).status_code == 403
    assert client.delete(f"/api/admin/entries/{manual['id']}", headers=T).status_code == 403
    assert client.post("/api/admin/entries", headers=T, json={"series": "A", "code": "B"}).status_code == 403
    for method, path in (("get", "/export"), ("get", "/llm"), ("get", "/audit"), ("get", "/accounts"), ("put", "/plans"), ("post", "/equipment")):
        r = getattr(client, method)("/api/admin" + path, headers=T, **({"json": {}} if method != "get" else {}))
        assert r.status_code == 403, path
    # reads still work, and the audit log names the person
    assert client.get("/api/admin/entries", headers=T).status_code == 200
    assert any(r["who"] == "李审核" and "通过案例" in r["detail"] for r in client.get("/api/admin/audit", headers=H).json())


def test_permissions_are_independent(client):
    _, T = make(client, "设备员", ["equipment"])
    assert client.post("/api/admin/equipment", headers=T, json={"tag": "ACC-1"}).status_code == 200
    assert client.post("/api/admin/entries/x/approve", headers=T).status_code == 403
    assert client.post("/api/admin/docs/x/extract", headers=T).status_code == 403
    _, M = make(client, "资料员", ["manuals"])
    assert client.post("/api/admin/equipment", headers=M, json={"tag": "ACC-2"}).status_code == 403
    assert client.post("/api/admin/docs/nope/clear-extracted", headers=M).status_code == 404  # allowed in: fails only because the doc is not there
    assert client.post("/api/admin/undo", headers=M).status_code in (200, 404)  # may take back its own clearing
    _, V = make(client, "只看", [])
    assert client.get("/api/admin/stats", headers=V).status_code == 200
    assert client.post("/api/admin/undo", headers=V).status_code == 403


def test_account_management_is_admin_only_and_token_shown_once(client):
    a, T = make(client, "张三", ["audit"])
    listed = client.get("/api/admin/accounts", headers=H).json()
    assert [x["name"] for x in listed["accounts"]] == ["张三"] and any(p["id"] == "audit" for p in listed["perms"])
    assert "token" not in str(listed) and "hash" not in str(listed)  # never shown again
    saved = (Path(main.settings.local_dir) / "accounts.json").read_text(encoding="utf-8")
    assert T["Authorization"][7:] not in saved  # only a hash on disk
    assert client.get("/api/admin/audit", headers=T).status_code == 200
    # duplicate, reserved, unknown permission, empty name
    for body in ({"name": "张三", "perms": []}, {"name": "管理员", "perms": []}, {"name": "x", "perms": ["root"]}, {"name": " ", "perms": []}):
        assert client.post("/api/admin/accounts", headers=H, json=body).status_code == 400, body
    # change permissions, disable, reset token, delete
    assert client.put(f"/api/admin/accounts/{a['id']}", headers=H, json={"perms": ["manuals", "audit", "manuals"]}).json()["perms"] == ["manuals", "audit"]
    assert client.put(f"/api/admin/accounts/{a['id']}", headers=H, json={"enabled": False}).status_code == 200
    r = client.get("/api/admin/ping", headers=T)
    assert r.status_code == 401 and "停用" in r.json()["detail"]
    client.put(f"/api/admin/accounts/{a['id']}", headers=H, json={"enabled": True})
    new = client.post(f"/api/admin/accounts/{a['id']}/reset-token", headers=H).json()["token"]
    assert client.get("/api/admin/ping", headers=T).status_code == 401  # the old token died
    assert client.get("/api/admin/ping", headers={"Authorization": "Bearer " + new}).status_code == 200
    assert client.delete(f"/api/admin/accounts/{a['id']}", headers=H).status_code == 200
    assert client.get("/api/admin/ping", headers={"Authorization": "Bearer " + new}).status_code == 401
    assert client.get("/api/admin/accounts", headers=H).json()["accounts"] == []


def test_accounts_survive_restore_and_stay_out_of_backup(client):
    import io
    import zipfile
    _, T = make(client, "留存", ["audit"])
    backup = client.get("/api/admin/export", headers=H).content
    assert "accounts.json" not in zipfile.ZipFile(io.BytesIO(backup)).namelist()
    assert client.post("/api/admin/restore", headers=H, files={"file": ("b.zip", backup)}).status_code == 200
    main.accounts.reload()
    assert client.get("/api/admin/ping", headers=T).status_code == 200
