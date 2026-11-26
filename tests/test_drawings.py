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


def test_far_away_objects_do_not_shrink_the_drawing(client):
    """A page frame scaled up and left millions of units away used to squeeze the real drawing into a speck."""
    import ezdxf

    d = ezdxf.new("R2010")
    m = d.modelspace()
    for i in range(40):
        m.add_line((i * 10, 0), (i * 10, 50))
    m.add_text("主体 251", height=5).set_placement((0, 60))
    for k in range(3):
        m.add_line((5e7 + k, -5e7), (6e7, -6e7))  # stray objects far off
    buf = io.StringIO()
    d.write(buf)
    rec = _up(client, data=buf.getvalue().encode()).json()
    assert rec["current"]["preview"] == "svg" and "3 个离图纸主体很远" in rec["current"]["error"]
    svg = client.get(f"/api/drawings/{rec['id']}/preview").content.decode()
    import re

    w, h = (int(x) for x in re.search(r'width="(\d+)" height="(\d+)"', svg).groups())
    assert max(w, h) == 2400  # a sane pixel size, not the real size in millimetres
    vb = [float(x) for x in re.search(r'viewBox="([^"]+)"', svg).group(1).split()]
    assert vb[2] / vb[3] < 20  # the body fills the view instead of being 1/100000 of it
    assert "主体 251" in svg and "stroke-width: 0;" not in svg


def test_batch_skips_identical_and_versions_changed(client):
    a = _up(client, batch="1").json()
    assert a["action"] == "new"
    b = _up(client, batch="1").json()  # same file, same numbers
    assert b["action"] == "skipped" and b["id"] == a["id"] and len(b["versions"]) == 1
    changed = DXF.replace("电机 251".encode(), "电机 251A".encode())
    c = _up(client, data=changed, batch="1").json()  # same title and numbers, different file
    assert c["action"] == "version" and c["id"] == a["id"] and c["current"]["v"] == 2 and c["current"]["note"] == "批量上传"
    d = _up(client, tags="251", batch="1").json()  # other numbers: a separate drawing
    assert d["action"] == "new" and d["id"] != a["id"]
    assert len(client.get("/api/admin/drawings", headers=H).json()["items"]) == 2
    assert _up(client).json()["action"] == "new"  # without the batch flag nothing is merged


def test_batch_skips_files_stored_before_checksums(client):
    a = _up(client).json()
    import json as _json

    path = Path(main.settings.local_dir) / "drawings.json"
    doc = _json.loads(path.read_text(encoding="utf-8"))
    items = doc["items"] if isinstance(doc, dict) else doc
    for it in items:
        for v in it["versions"]:
            v.pop("sha", None)
    path.write_text(_json.dumps(doc), encoding="utf-8")
    main.drawings.reload()
    assert _up(client, batch="1").json()["action"] == "skipped" and a["id"]


def test_device_home_card_only_for_exact_number_and_hides_notes(client):
    import time as _t

    dev = main.equip.add({"tag": "251", "name": "一号皮带电机", "location": "主厂房", "series": "ACS550", "brand": "ABB", "power_kw": 22, "interval_days": 30, "notes": "内部备注：不要公开"})
    main.equip.add({"tag": "2510", "name": "别的设备"})
    _up(client, tags="2510")  # partial matches are listed only when they have drawings
    for i in range(3):
        main.equip.log_add(dev["id"], {"code": "E04", "cause": "过流", "remedy": "查电机绝缘", "ts": _t.time() - i * 86400})
    main.equip.log_add(dev["id"], {"code": "E09", "cause": "x" * 300, "remedy": "y"})
    g = client.get("/api/drawings/search", params={"q": "251"}).json()["groups"]
    assert [x["tag"] for x in g] == ["251", "2510"]
    card = g[0]["device"]
    assert card["brand"] == "ABB" and card["power_kw"] == 22 and card["faults_total"] == 4
    assert card["maintenance"]["interval_days"] == 30 and isinstance(card["maintenance"]["days_left"], int)
    assert card["repeats"] == [{"code": "E04", "n": 3}]
    assert len(card["recent"]) == 4 and len(card["recent"][0]["cause"]) <= 100
    assert "notes" not in card and "不要公开" not in str(g)
    assert g[1]["device"] is None  # a partial match is just a list entry
    only = client.get("/api/drawings/search", params={"q": "999"}).json()["groups"]
    assert only == []


def test_device_card_hides_unapproved_case_faults(client):
    dev = main.equip.add({"tag": "300", "name": "泵"})
    main.equip.log_add(dev["id"], {"code": "F1", "cause": "c", "case_id": "gone-case"})  # the case no longer exists
    g = client.get("/api/drawings/search", params={"q": "300"}).json()["groups"]
    assert g[0]["device"]["recent"] == [] and g[0]["device"]["faults_total"] == 0


def test_search_by_drawing_name_and_admin_gaps(client):
    main.equip.add({"tag": "251", "name": "一号皮带电机"})
    main.equip.add({"tag": "300", "name": "水泵"})
    _up(client, title="皮带机主回路图", tags="251")
    _up(client, title="水泵控制图", tags="999")  # 999 is not in the ledger
    g = client.get("/api/drawings/search", params={"q": "主回路"}).json()["groups"]
    assert [x["tag"] for x in g] == ["251"]
    assert [x["tag"] for x in client.get("/api/drawings/search", params={"q": "一次回路图"}).json()["groups"]] == ["251", "999"]  # by type
    assert client.get("/api/drawings/search", params={"q": "回"}).json()["groups"] == []  # one character is too vague
    adm = client.get("/api/admin/drawings", headers=H).json()
    assert {d["tag"]: d["n"] for d in adm["devices"]} == {"251": 1, "300": 0}
    assert adm["unknown_tags"] == ["999"]
