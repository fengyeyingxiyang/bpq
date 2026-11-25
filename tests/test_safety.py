import io
import shutil
import zipfile

import pytest

from fastapi.testclient import TestClient

from pathlib import Path

from app import main
from tests.test_extract_api import ABB_STYLE, H, _extract_and_accept, client, make_manual  # noqa: F401


@pytest.fixture(autouse=True)
def _fresh_undo():
    shutil.rmtree(main.snaps.dir, ignore_errors=True)  # earlier tests leave snapshots behind


def _entries(client):
    return client.get("/api/admin/entries", headers=H).json()


def test_undo_restores_a_cleared_extraction(client):
    doc = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    assert _extract_and_accept(client, doc)["added"] == 7
    client.post("/api/admin/entries", headers=H, json={"series": "ACS580", "code": "MINE", "name": "手工"})
    before = {e["id"] for e in _entries(client)}
    client.post(f"/api/admin/docs/{doc}/clear-extracted", headers=H)
    assert len(_entries(client)) == 1
    res = client.post("/api/admin/undo", headers=H).json()
    assert res["entries"] == 7 and res["candidates"] == 0
    assert {e["id"] for e in _entries(client)} == before
    # the codes are searchable again right away
    assert client.get("/api/lookup", params={"code": "2310"}).status_code in (200, 404)
    # nothing left to undo
    assert client.post("/api/admin/undo", headers=H).status_code == 404


def test_undo_brings_back_discarded_candidates_and_single_deletes(client):
    doc = make_manual(client, "ABB_ACS580_firmware_manual", ABB_STYLE)
    jid = client.post(f"/api/admin/docs/{doc}/extract", headers=H, data={"mode": "rule"}).json()["job"]
    from tests.test_extract_api import wait_job
    wait_job(client, jid)
    n = len(client.get("/api/admin/candidates", headers=H).json())
    assert n > 0
    client.post("/api/admin/candidates/discard", headers=H, json={"doc": doc})
    assert client.get("/api/admin/candidates", headers=H).json() == []
    assert client.post("/api/admin/undo", headers=H).json()["candidates"] == n
    assert len(client.get("/api/admin/candidates", headers=H).json()) == n
    e = client.post("/api/admin/entries", headers=H, json={"series": "X1", "code": "E1", "name": "n"}).json()
    client.delete(f"/api/admin/entries/{e['id']}", headers=H)
    assert client.post("/api/admin/undo", headers=H).json()["entries"] == 1
    assert [x["code"] for x in _entries(client)] == ["E1"]


def test_view_token_reads_but_cannot_change(client, monkeypatch):
    monkeypatch.setattr(main.settings, "_extra_tokens", [("小王", "look-token", "viewer"), ("李四", "li-token", "admin")])
    V = {"Authorization": "Bearer look-token"}
    ping = client.get("/api/admin/ping", headers=V).json()
    assert ping["role"] == "viewer" and ping["who"] == "小王"
    assert client.get("/api/admin/entries", headers=V).status_code == 200
    assert client.post("/api/admin/entries", headers=V, json={"series": "A", "code": "B"}).status_code == 403
    assert client.delete("/api/admin/entries/x", headers=V).status_code == 403
    for path in ("/export", "/llm", "/audit", "/undo"):
        assert client.get("/api/admin" + path, headers=V).status_code == 403, path
    assert client.get("/api/admin/ping", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/admin/ping", headers={"Authorization": "Bearer li-token"}).json()["who"] == "李四"


def test_audit_log_records_who_did_what(client, monkeypatch):
    monkeypatch.setattr(main.settings, "_extra_tokens", [("李四", "li-token", "admin")])
    L = {"Authorization": "Bearer li-token"}
    e = client.post("/api/admin/entries", headers=L, json={"series": "ZZ9", "code": "F77", "name": "测试"}).json()
    client.delete(f"/api/admin/entries/{e['id']}", headers=L)
    client.post("/api/admin/entries", headers=H, json={"series": "ZZ9", "code": "F78", "name": "x"})
    log = client.get("/api/admin/audit", headers=H).json()
    mine = [r for r in log if r["who"] == "李四"]
    assert any("删除 ZZ9 F77" in r["detail"] for r in mine)
    assert any(r["who"] == "管理员" and "新增 ZZ9 F78" in r["detail"] for r in log)
    assert log[0]["ts"] >= log[-1]["ts"]
    assert all("token" not in str(r).lower() for r in log)


def _zip_of(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, t in files.items():
            z.writestr(n, t)
    return buf.getvalue()


def test_restore_backup_roundtrip_and_safety_copy(client):
    client.post("/api/admin/entries", headers=H, json={"series": "KEEP", "code": "K1", "name": "备份里的"})
    backup = client.get("/api/admin/export", headers=H).content
    # change things after the backup was taken
    for e in _entries(client):
        client.delete(f"/api/admin/entries/{e['id']}", headers=H)
    client.post("/api/admin/entries", headers=H, json={"series": "NEW", "code": "N1", "name": "备份后的"})
    r = client.post("/api/admin/restore", headers=H, files={"file": ("b.zip", backup)})
    assert r.status_code == 200, r.text
    assert [e["code"] for e in _entries(client)] == ["K1"]
    assert client.get("/api/series").json()  # still serving
    # the state before the restore was saved, so the restore itself can be reversed
    safety = main.store.root / "_backups" / r.json()["safety_copy"]
    assert safety.is_file()
    again = client.post("/api/admin/restore", headers=H, files={"file": ("s.zip", safety.read_bytes())})
    assert [e["code"] for e in _entries(client)] == ["N1"] and again.status_code == 200
    # the safety copies and undo snapshots are not part of a backup
    names = zipfile.ZipFile(io.BytesIO(client.get("/api/admin/export", headers=H).content)).namelist()
    assert not any(n.startswith(("_backups", "undo", "audit")) for n in names)


def test_restore_rejects_bad_files(client):
    client.post("/api/admin/entries", headers=H, json={"series": "KEEP", "code": "K1", "name": "x"})
    for name, data in (
        ("not.zip", b"hello"),
        ("empty.zip", _zip_of({"readme.txt": "hi"})),
        ("evil.zip", _zip_of({"entries.json": "[]", "../evil.txt": "x"})),
    ):
        r = client.post("/api/admin/restore", headers=H, files={"file": (name, data)})
        assert r.status_code == 400, name
    assert [e["code"] for e in _entries(client)] == ["K1"]  # nothing was touched


def test_restore_accepts_a_backup_with_only_settings_and_drawings(client):
    """A fresh install has no entries yet; its backup holds just site.json / drawings / stats and must still restore."""
    import json

    back = _zip_of({
        "site.json": json.dumps({"title": "备份站", "subtitle": "", "drawings_download": True}),
        "usage.json": "{}",
        "events.jsonl": "",
        "drawings.json": "[]",
        "drawings/ab12cd34/v1.dxf": "0\nEOF\n",
    })
    r = client.post("/api/admin/restore", headers=H, files={"file": ("fault-assistant-local.zip", back)})
    assert r.status_code == 200, r.text
    assert client.get("/api/site").json()["title"] == "备份站" and client.get("/api/site").json()["drawings_download"] is True
    assert (Path(main.settings.local_dir) / "drawings" / "ab12cd34" / "v1.dxf").is_file()
    assert client.post("/api/admin/restore", headers=H, files={"file": ("x.zip", _zip_of({"readme.txt": "hi"}))}).status_code == 400  # still rejects strangers
