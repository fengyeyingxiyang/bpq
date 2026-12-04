import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import main

H = {"Authorization": "Bearer test-token"}


@pytest.fixture()
def client():
    main._hits.clear()
    main._admin_fail.clear()
    with TestClient(main.app) as c:  # one event loop, so background import tasks keep running
        yield c
        main._admin_fail.clear()
        for d in c.get("/api/admin/docs", headers=H).json():
            c.delete(f"/api/admin/docs/{d['id']}", headers=H)
        for e in c.get("/api/admin/entries", headers=H).json():
            c.delete(f"/api/admin/entries/{e['id']}", headers=H)


def png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), "white").save(buf, "PNG")
    return buf.getvalue()


def test_graceful_shutdown_requires_managed_server(client):
    r = client.post("/api/admin/shutdown", headers=H)
    assert r.status_code == 409
    assert "没有可控的服务实例" in r.json()["detail"]


def test_admin_can_gracefully_shutdown_server(client, monkeypatch):
    from types import SimpleNamespace
    server = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(main.app.state, "uvicorn_server", server, raising=False)
    r = client.post("/api/admin/shutdown", headers=H)
    assert r.status_code == 202, r.text
    assert r.json()["ok"] is True
    assert server.should_exit is True


def test_requires_token(client):
    assert client.get("/api/admin/entries").status_code == 401
    assert client.get("/api/admin/entries", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/admin/ping", headers=H).status_code == 200
    assert client.get("/api/admin/ping", headers={"X-Admin-Token": "test-token"}).status_code == 200


def test_brute_force_lockout(client):
    for _ in range(10):
        client.get("/api/admin/ping", headers={"Authorization": "Bearer bad"})
    assert client.get("/api/admin/ping", headers=H).status_code == 429


def test_admin_disabled_without_token(client, monkeypatch):
    monkeypatch.setattr(main.settings, "admin_token", "")
    assert client.get("/api/admin/ping", headers=H).status_code == 503


def test_local_entry_shows_in_diagnose(client):
    r = client.post(
        "/api/admin/entries",
        headers=H,
        json={"series": "atv320", "code": "XZ99", "name": "皮带机现场故障", "cause": "编码器线松", "remedy": "紧固 X3 端子", "reset": "power"},
    )
    assert r.status_code == 200, r.text
    j = client.post("/api/diagnose", data={"code": "XZ99"}).json()
    assert j["entries"][0]["origin"] == "local" and j["entries"][0]["series"] == "ATV320"
    assert "紧固 X3" in j["answer"]
    eid = r.json()["id"]
    assert client.delete(f"/api/admin/entries/{eid}", headers=H).status_code == 200
    assert not client.post("/api/diagnose", data={"code": "XZ99"}).json()["entries"]


def test_doc_text_and_image_roundtrip(client):
    r = client.post(
        "/api/admin/docs",
        headers=H,
        data={"title": "1号皮带 ATV320 接线", "kind": "wiring", "series": "ATV320", "codes": "OCF", "text": "DI1 接启动按钮，端子 X1:3 到 变频器 DI1", "ai_read": "false"},
        files=[("files", ("wire.png", png(), "image/png"))],
    )
    assert r.status_code == 200, r.text
    doc = r.json()["doc"]
    assert doc["files"][0]["type"] == "image"
    j = client.post("/api/diagnose", data={"code": "OCF", "series": "ATV320"}).json()
    assert any(n["title"] == "1号皮带 ATV320 接线" for n in j["notes"])
    name = doc["files"][0]["name"]
    f = client.get(f"/api/docs/{doc['id']}/files/{name}")
    assert f.status_code == 200 and f.headers["content-type"] == "image/jpeg"
    # free-text search without a code
    j = client.post("/api/diagnose", data={"note": "X1:3 DI1 启动按钮"}).json()
    assert j["notes"]


def test_file_path_traversal_blocked(client):
    for bad in ("../../etc/passwd", "..%2f..%2fetc%2fpasswd", "nothere.jpg"):
        assert client.get(f"/api/docs/xx/files/{bad}").status_code in (404, 400)


def test_txt_upload_searchable(client):
    r = client.post(
        "/api/admin/docs",
        headers=H,
        data={"title": "案例", "kind": "case", "series": "", "codes": "", "text": ""},
        files=[("files", ("case.txt", "2号泵 SCF1 故障：电机线对地绝缘低，更换电缆后恢复".encode(), "text/plain"))],
    )
    assert r.status_code == 200, r.text
    j = client.post("/api/diagnose", data={"code": "SCF1"}).json()
    assert any("绝缘" in n["snippet"] for n in j["notes"])


def test_bad_kind_and_upload_limit(client, monkeypatch):
    r = client.post("/api/admin/docs", headers=H, data={"title": "x", "kind": "evil", "text": "a"})
    assert r.status_code == 200 and r.json()["doc"]["kind"] == "note"  # unknown kind -> note
    assert client.post("/api/admin/docs", headers=H, data={"title": " ", "kind": "note", "text": "a"}).status_code == 400
    monkeypatch.setattr(main.settings, "max_upload_mb", 0.0001)
    r = client.post(
        "/api/admin/docs", headers=H, data={"title": "big", "kind": "note", "text": "a"},
        files=[("files", ("a.txt", b"x" * 5000, "text/plain"))],
    )
    assert r.status_code == 413


def test_export_zip(client):
    client.post("/api/admin/docs", headers=H, data={"title": "t", "kind": "note", "text": "hello"})
    r = client.get("/api/admin/export", headers=H)
    assert r.status_code == 200 and r.content[:2] == b"PK"


def test_admin_page_served(client):
    r = client.get("/admin/")
    assert r.status_code == 200 and "知识库管理" in r.text
    assert client.get("/admin", follow_redirects=True).status_code == 200


def test_import_url_allowlist(client):
    for bad in ("http://download.se.com/a.pdf", "https://evil.example.com/a.pdf", "https://download.se.com@evil.com/a.pdf",
                "https://127.0.0.1/a.pdf", "file:///etc/passwd", "https://download.se.com:8443/a.pdf"):
        r = client.post("/api/admin/import-url", headers=H, data={"url": bad})
        assert r.status_code == 400, bad


def test_import_url_job(client, monkeypatch):
    import io
    from pypdf import PdfWriter
    from app import importer

    w = PdfWriter()
    w.add_blank_page(200, 200)
    buf = io.BytesIO()
    w.write(buf)

    async def fake_fetch(url, max_bytes, timeout=120):
        return buf.getvalue()

    monkeypatch.setattr(importer, "fetch_pdf", fake_fetch)
    r = client.post("/api/admin/import-url", headers=H, data={"url": "https://download.se.com/doc/X/x.pdf", "title": "测试手册", "series": "ATV320"})
    assert r.status_code == 200, r.text
    import time
    for _ in range(50):
        jobs = client.get("/api/admin/import-jobs", headers=H).json()
        if jobs and jobs[0]["state"] != "running":
            break
        time.sleep(0.1)
    assert jobs[0]["state"] == "done", jobs
    assert any(d["title"] == "测试手册" and d["kind"] == "manual" for d in client.get("/api/admin/docs", headers=H).json())


def test_catalog(client):
    cat = client.get("/api/admin/catalog", headers=H).json()
    official_prefixes = (
        "https://download.se.com/",
        "https://www.se.com/",
        "https://www.schneider-electric.cn/",
        "https://cache.industry.siemens.com/",
        "https://support.industry.siemens.com/",
        "https://www.inovance.com/",
        "https://www.inovance.eu/",
        "https://portal-file.inovance.com/",
        "https://www.invt.com/",
        "https://www.invt.com.cn/",
        "https://library.e.abb.com/",
        "https://new.abb.com/",
        "https://assets.danfoss.com/",
        "https://www.danfoss.com/",
        "https://www.rockwellautomation.com/",
        "https://www.rockwellautomation.com.cn/",
        "https://literature.rockwellautomation.com/",
        "https://cert-portal.siemens.com/",
        "https://www.cn-nf.com/",
        "https://www.wolong.com.cn/",
        "https://www.wechat.siemens.com.cn/",
    )
    assert len(cat) >= 6
    assert all(c["url"].startswith(official_prefixes) for c in cat)


def test_redirect_must_stay_on_allowlist():
    import asyncio
    import httpx
    from app import importer

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "download.se.com":
            return httpx.Response(302, headers={"location": "https://evil.example.com/x.pdf"})
        raise AssertionError("must not be requested")

    real = httpx.AsyncClient
    monkey = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)  # noqa: E731
    importer.httpx.AsyncClient = monkey
    try:
        with pytest.raises(importer.ImportError_):
            asyncio.run(importer.fetch_pdf("https://download.se.com/doc/a.pdf", 1000))
    finally:
        importer.httpx.AsyncClient = real


def test_health_explains_disabled_admin(client, monkeypatch):
    monkeypatch.setattr(main.settings, "admin_token", "")
    h = client.get("/api/health").json()
    assert h["admin"] is False and "env_files" in h["admin_hint"]
    monkeypatch.setattr(main.settings, "admin_token", "test-token")
    assert client.get("/api/health").json()["admin_hint"] is None


def test_token_quotes_stripped(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", '"abc123"')
    from app.config import Settings
    assert Settings().admin_token == "abc123"


def test_env_example_hint(monkeypatch, tmp_path):
    from app import config
    (tmp_path / ".env.example").write_text("ADMIN_TOKEN=abc123\n", encoding="utf-8")
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    hint = config.Settings().admin_hint()
    assert hint["example_has_token"] is True


def test_dotenv_txt_variant(monkeypatch, tmp_path):
    from app import config
    (tmp_path / ".env.txt").write_text("MY_TEST_VAR_X=hello\n", encoding="utf-8")
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MY_TEST_VAR_X", raising=False)
    config.load_dotenv()
    import os
    assert os.environ.get("MY_TEST_VAR_X") == "hello"
    monkeypatch.delenv("MY_TEST_VAR_X", raising=False)


def test_missing_expert_file_falls_back_to_bundle(tmp_path):
    from app.expert import Expert
    from app.kb import KnowledgeBase
    (tmp_path / "x.psv").write_text("# series: X1\nAAA|名|因|法|power\n", encoding="utf-8")
    ex = Expert(tmp_path)  # tmp_path has no expert/families.json -> bundled copy is used
    assert len(ex.families) >= 12
    kb = KnowledgeBase(tmp_path, fallback_dir="data")
    assert "X1" in kb.series and "ATV900" in kb.series  # old external folder + bundled series


def test_site_title_default_and_custom(client):
    j = client.get("/api/site").json()
    assert j["title"] == "设备故障查询"
    r = client.put("/api/admin/site", headers=H, json={"title": "  某某矿  变频器查询系统 ", "subtitle": "仅限厂内使用"})
    assert r.status_code == 200 and r.json()["title"] == "某某矿 变频器查询系统"
    assert client.get("/api/site").json() == {"title": "某某矿 变频器查询系统", "subtitle": "仅限厂内使用", "drawings_download": False}
    assert client.put("/api/admin/site", json={"title": "x"}).status_code == 401
    assert len(client.put("/api/admin/site", headers=H, json={"title": "长" * 100}).json()["title"]) == 40
    client.put("/api/admin/site", headers=H, json={"title": ""})  # reset
    assert client.get("/api/site").json()["title"] == "设备故障查询"


def test_site_title_from_env(client, monkeypatch):
    monkeypatch.setattr(main.settings, "site_title", "环境变量标题")
    assert client.get("/api/site").json()["title"] == "环境变量标题"


def test_home_access_code_gate_unlock_change_and_disable(client, monkeypatch, tmp_path):
    from app.site_access import COOKIE_NAME

    monkeypatch.setattr(main.settings, "local_dir", str(tmp_path))

    # The admin console remains available while the public workspace is locked.
    saved = client.put(
        "/api/admin/site/access",
        headers=H,
        json={"enabled": True, "access_code": "2468"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"enabled": True, "has_code": True}
    stored = (tmp_path / "site.json").read_text(encoding="utf-8")
    assert "2468" not in stored
    assert len(__import__("json").loads(stored)["access"]["hash"]) == 64
    assert client.get("/admin/").status_code == 200

    locked = client.get("/")
    assert locked.status_code == 200
    assert "请输入访问码" in locked.text
    assert client.get("/tools.html").text == locked.text
    assert client.get("/index.html").text == locked.text
    assert client.get("/api/health").status_code == 401
    assert client.get("/api/site").status_code == 401

    wrong = client.post("/api/access/unlock", json={"code": "0000"})
    assert wrong.status_code == 401
    assert "访问码不正确" in wrong.json()["detail"]

    unlocked = client.post("/api/access/unlock", json={"code": "2468"})
    assert unlocked.status_code == 200, unlocked.text
    assert COOKIE_NAME in unlocked.headers.get("set-cookie", "")
    assert client.get("/").status_code == 200
    assert 'id="modeFault"' in client.get("/").text
    assert client.get("/tools.html").status_code == 200
    assert client.get("/api/health").status_code == 200

    # Saving the normal site title must not erase the access-code settings.
    title = client.put(
        "/api/admin/site",
        headers=H,
        json={"title": "测试查询首页", "subtitle": "内部使用"},
    )
    assert title.status_code == 200
    assert client.get("/api/admin/site/access", headers=H).json() == {
        "enabled": True,
        "has_code": True,
    }

    # Changing the code rotates the signing secret, so old browser sessions no longer work.
    changed = client.put(
        "/api/admin/site/access",
        headers=H,
        json={"enabled": True, "access_code": "97531"},
    )
    assert changed.status_code == 200
    assert "请输入访问码" in client.get("/").text
    assert client.post("/api/access/unlock", json={"code": "2468"}).status_code == 401
    assert client.post("/api/access/unlock", json={"code": "97531"}).status_code == 200
    assert 'id="modeFault"' in client.get("/").text

    disabled = client.put(
        "/api/admin/site/access",
        headers=H,
        json={"enabled": False},
    )
    assert disabled.status_code == 200
    assert disabled.json() == {"enabled": False, "has_code": True}
    assert 'id="modeFault"' in client.get("/").text


def test_home_access_code_requires_code_before_enabling(client, monkeypatch, tmp_path):
    monkeypatch.setattr(main.settings, "local_dir", str(tmp_path))
    result = client.put(
        "/api/admin/site/access",
        headers=H,
        json={"enabled": True},
    )
    assert result.status_code == 400
    assert "请先设置访问码" in result.json()["detail"]
    assert client.get("/").status_code == 200
    assert 'id="modeFault"' in client.get("/").text


def test_home_access_code_inputs_are_bounded_and_rate_limited(client, monkeypatch, tmp_path):
    import app.site_access as site_access

    monkeypatch.setattr(main.settings, "local_dir", str(tmp_path))
    site_access._unlock_failures.clear()
    try:
        configured = client.put(
            "/api/admin/site/access",
            headers=H,
            json={"enabled": True, "access_code": "2468"},
        )
        assert configured.status_code == 200, configured.text

        # API callers must not bypass the browser's 4-64 character input limit.
        assert client.put(
            "/api/admin/site/access",
            headers=H,
            json={"enabled": False, "access_code": "x" * 65},
        ).status_code == 422
        assert client.post("/api/access/unlock", json={"code": "123"}).status_code == 422
        assert client.post("/api/access/unlock", json={"code": "x" * 65}).status_code == 422

        for _ in range(10):
            response = client.post("/api/access/unlock", json={"code": "0000"})
            assert response.status_code == 401, response.text

        # Once the IP reaches the configured threshold, even a correct code is throttled.
        assert client.post("/api/access/unlock", json={"code": "2468"}).status_code == 429
    finally:
        site_access._unlock_failures.clear()


def test_admin_access_settings_requires_settings_permission(client):
    # An account without settings permission cannot inspect or change the public access gate.
    acct, token = main.accounts.add("只读设备管理员", ["equipment"], {"管理员"})
    headers = {"Authorization": "Bearer " + token}
    read_response = client.get("/api/admin/site/access", headers=headers)
    assert read_response.status_code == 403
    write_response = client.put(
        "/api/admin/site/access",
        headers=headers,
        json={"enabled": True, "access_code": "1234"},
    )
    assert write_response.status_code == 403
    main.accounts.delete(acct["id"])

