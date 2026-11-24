import io
import shutil
from pathlib import Path

import pytest

from app import main
from tests.test_extract_api import H, client  # noqa: F401

DXF = (
    "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1021\n0\nENDSEC\n"  # AC1021 = UTF-8 text, like every DXF from 2007 on
    "0\nSECTION\n2\nENTITIES\n"
    "0\nLINE\n8\n0\n10\n0\n20\n0\n30\n0\n11\n100\n21\n50\n31\n0\n"
    "0\nCIRCLE\n8\n0\n10\n50\n20\n20\n30\n0\n40\n15\n"
    "0\nTEXT\n8\n0\n10\n0\n20\n60\n30\n0\n40\n5\n1\n电机 251\n"
    "0\nENDSEC\n0\nEOF\n"
).encode("utf-8")


def _png() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (3000, 1200), "white").save(out, "PNG")
    return out.getvalue()


def _pdf() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (400, 300), "white").save(out, "PDF")
    return out.getvalue()


@pytest.fixture(autouse=True)
def _clean():
    root = Path(main.settings.local_dir)
    shutil.rmtree(root / "drawings", ignore_errors=True)
    for n in ("drawings.json", "site.json", "equipment.json"):
        (root / n).unlink(missing_ok=True)
    main.drawings.reload()
    main.equip.reload()


def _up(client, name="a.dxf", data=DXF, title="一次回路图", tags="251, 252", headers=H, **kw):
    return client.post("/api/admin/drawings", headers=headers, data={"title": title, "tags": tags, "kind": "一次回路图", **kw}, files={"file": (name, data)})


def test_upload_dxf_preview_and_search_by_number(client):
    main.equip.add({"tag": "251", "name": "一号皮带电机", "location": "主厂房"})
    r = _up(client)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["tags"] == ["251", "252"] and d["current"]["preview"] == "svg"
    g = client.get("/api/drawings/search", params={"q": "251"}).json()
    assert g["groups"][0]["tag"] == "251" and g["groups"][0]["name"] == "一号皮带电机"
    assert g["groups"][0]["drawings"][0]["title"] == "一次回路图"
    pv = client.get(f"/api/drawings/{d['id']}/preview")
    assert pv.status_code == 200 and pv.headers["content-type"].startswith("image/svg") and b"<text" in pv.content and "电机 251".encode() in pv.content
    assert [x["tag"] for x in client.get("/api/drawings/search", params={"q": "25"}).json()["groups"]] == ["251", "252"]  # partial number
    assert client.get("/api/drawings/search", params={"q": "999"}).json()["groups"] == []


def test_download_switch_controls_originals(client):
    d = _up(client).json()
    url = f"/api/drawings/{d['id']}/file"
    assert client.get(url).status_code == 403  # off by default: preview only
    assert client.get("/api/drawings/search", params={"q": "251"}).json()["download"] is False
    assert client.put("/api/admin/site", headers=H, json={"title": "", "drawings_download": True}).json()["drawings_download"] is True
    r = client.get(url)
    assert r.status_code == 200 and r.content == DXF
    assert client.get("/api/site").json()["drawings_download"] is True
    # saving the title without mentioning the switch leaves it alone
    assert client.put("/api/admin/site", headers=H, json={"title": "我的站"}).json()["drawings_download"] is True
    client.put("/api/admin/site", headers=H, json={"title": "", "drawings_download": False})
    assert client.get(url).status_code == 403
    # a logged-in admin can always take the original
    assert client.get(f"/api/admin/drawings/{d['id']}/file", headers=H).content == DXF


def test_dwg_is_stored_without_preview_and_pdf_image_work(client):
    dwg = _up(client, "x.dwg", b"AC1027" + b"\0" * 200)
    assert dwg.status_code == 200 and dwg.json()["current"]["preview"] is None and "DXF" in dwg.json()["current"]["error"]
    assert client.get(f"/api/drawings/{dwg.json()['id']}/preview").status_code == 404
    pdf = _up(client, "x.pdf", _pdf(), title="PDF 图").json()
    assert pdf["current"]["preview"] == "pdf" and pdf["current"]["pages"] == 1
    p = client.get(f"/api/drawings/{pdf['id']}/preview?page=1")
    assert p.status_code == 200 and p.content[:4] == b"\x89PNG"
    img = _up(client, "x.png", _png(), title="照片").json()
    q = client.get(f"/api/drawings/{img['id']}/preview")
    from PIL import Image

    assert max(Image.open(io.BytesIO(q.content)).size) <= 2400  # a resized copy, not the original


def test_rejects_bad_files_and_missing_fields(client):
    assert _up(client, "x.exe", b"MZ").status_code == 400
    assert _up(client, "x.pdf", b"not a pdf").status_code == 400
    assert _up(client, "x.dwg", b"hello").status_code == 400
    assert _up(client, "x.png", b"nope").status_code == 400
    assert _up(client, tags="").status_code == 400
    assert _up(client, title="").status_code == 400
    assert client.get("/api/admin/drawings").status_code == 401
    assert client.post("/api/admin/drawings", data={"title": "a", "tags": "1"}, files={"file": ("a.dxf", DXF)}).status_code == 401


def test_versions_edit_and_remove_keep_files(client):
    d = _up(client).json()
    v2 = client.post(f"/api/admin/drawings/{d['id']}/versions", headers=H, data={"note": "整改后"}, files={"file": ("b.dxf", DXF)}).json()
    assert v2["current"]["v"] == 2 and len(v2["versions"]) == 2
    assert client.get(f"/api/admin/drawings/{d['id']}/file?v=1", headers=H).status_code == 200  # old version still there
    e = client.put(f"/api/admin/drawings/{d['id']}", headers=H, json={"title": "新名", "kind": "接线图", "tags": "260"}).json()
    assert e["tags"] == ["260"] and client.get("/api/drawings/search", params={"q": "251"}).json()["groups"] == []
    assert client.delete(f"/api/admin/drawings/{d['id']}", headers=H).status_code == 200
    assert client.get("/api/drawings/search", params={"q": "260"}).json()["groups"] == []
    assert (Path(main.settings.local_dir) / "drawings" / d["id"] / "v1.dxf").is_file()  # hidden, never deleted from disk
    assert client.get(f"/api/drawings/{d['id']}/preview").status_code == 404


def test_qr_and_permission_rule(client):
    r = client.get("/api/drawings/qr", params={"tag": "251"})
    assert r.status_code == 200 and b"<svg" in r.content
    assert client.get("/api/drawings/qr").status_code == 400
    from app.accounts import required

    assert required("POST", "drawings") == ("equipment",) and required("DELETE", "drawings/abc") == ("equipment",)
    assert required("PUT", "site") == ("settings",)
