import io
import os

os.environ["LLM_PROVIDER"] = "none"

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import main


@pytest.fixture()
def client():
    main._hits.clear()
    return TestClient(main.app)


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["llm"] == "none"


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "设备故障查询" in r.text


def test_series(client):
    ids = {s["id"] for s in client.get("/api/series").json()}
    assert "ATV600" in ids


def test_diagnose_code(client):
    r = client.post("/api/diagnose", data={"code": "OCF", "series": "ATV600"})
    j = r.json()
    assert r.status_code == 200
    assert j["mode"] == "kb" and j["codes"] == ["OCF"]
    assert j["entries"][0]["series"] == "ATV600"
    assert "OCF" in j["answer"]


def test_diagnose_searches_public_case_for_catalog_only_series(client):
    from app.deps import settings, store
    from app.public_cases import seed_public_cases
    seed_public_cases(store, settings.data_dir)
    direct = store.search(["F0022"], "F0022", "MM440", limit=5)
    assert direct, store.stats()
    r = client.post("/api/diagnose", data={"code": "F0022", "series": "MM440"})
    j = r.json()
    assert r.status_code == 200
    assert j["series"] == "MM440"
    assert j["codes"] == ["F0022"]
    assert j["entries"] == []  # no MM440 PSV fault table is bundled
    assert any(
        item["series"] == "MM440" and "F0022" in item["snippet"]
        for item in j["notes"]
    ), {"notes": j["notes"], "warnings": j["warnings"], "series": j["series"], "codes": j["codes"]}


def test_diagnose_infers_series_from_explicit_model_in_note(client):
    r = client.post(
        "/api/diagnose",
        data={"code": "OCF", "note": "设备型号 ATV600，运行时报 OCF"},
    )
    j = r.json()
    assert r.status_code == 200
    assert j["series"] == "ATV600" and j["series_inferred"] is True
    assert j["entries"] and all(item["series"] == "ATV600" for item in j["entries"])
    assert any("识别到设备系列" in warning for warning in j["warnings"])


def test_explicit_series_selection_overrides_model_text(client):
    r = client.post(
        "/api/diagnose",
        data={"code": "OCF", "series": "ATV600", "note": "设备型号 ATV320"},
    )
    j = r.json()
    assert r.status_code == 200
    assert j["series"] == "ATV600" and j["series_inferred"] is False
    assert j["entries"] and all(item["series"] == "ATV600" for item in j["entries"])


def test_diagnose_unknown_code(client):
    j = client.post("/api/diagnose", data={"code": "ZZZZ9"}).json()
    assert j["mode"] == "none" and j["entries"] == []


def test_explicit_code_tokens_accept_lowercase_short_alpha_codes():
    from app.routes_public import _explicit_code_tokens

    assert _explicit_code_tokens("ocf") == ["OCF"]
    assert _explicit_code_tokens("f0022") == ["f0022"]


def test_diagnose_preserves_and_searches_mixed_explicit_codes(client):
    from app.deps import settings, store
    from app.public_cases import seed_public_cases

    seed_public_cases(store, settings.data_dir)
    j = client.post(
        "/api/diagnose",
        data={"code": "OCF F0022", "series": "MM440"},
    ).json()
    assert j["codes"] == ["OCF", "F0022"]
    assert j["series"] == "MM440"
    assert any(
        item["series"] == "MM440" and "F0022" in item["snippet"]
        for item in j["notes"]
    ), {"notes": j["notes"], "warnings": j["warnings"]}


def test_empty_request_rejected(client):
    assert client.post("/api/diagnose", data={}).status_code == 400


def test_image_without_llm_warns(client):
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(buf, "PNG")
    r = client.post(
        "/api/diagnose",
        data={"code": "SCF1"},
        files={"image": ("p.png", buf.getvalue(), "image/png")},
    )
    j = r.json()
    assert r.status_code == 200 and j["codes"] == ["SCF1"]
    assert any("照片" in w for w in j["warnings"])


def test_bad_image_rejected(client):
    r = client.post(
        "/api/diagnose",
        data={"code": "OCF"},
        files={"image": ("x.jpg", b"not an image", "image/jpeg")},
    )
    assert r.status_code == 400


def test_rate_limit(client, monkeypatch):
    monkeypatch.setattr(main.settings, "rate_limit_per_min", 2)
    for _ in range(2):
        assert client.post("/api/diagnose", data={"code": "OCF"}).status_code == 200
    assert client.post("/api/diagnose", data={"code": "OCF"}).status_code == 429



def test_drive_research_api(client):
    r = client.get("/api/drive-research")
    assert r.status_code == 200
    data = r.json()
    assert data["counts"]["models"] >= 10
    assert data["counts"]["manuals"] >= 40
    assert data["counts"]["fault_cases"] >= 30
    assert data["counts"]["case_archive"] >= 60
    models = {(x["brand"], x["series"]): x["status"] for x in data["equipment"]}
    assert models[("ABB", "ACS880")] == "现场在用"
    assert models[("Rockwell Automation / AB", "PowerFlex 755")] == "现场在用"
    assert any("6SR5502" in x["series"] for x in data["equipment"])
    assert any("PowerFlex 755" in " ".join(x["models"]) for x in data["manuals"])
    assert any(x["code"] == "E002.1" and "MD520" in x["models"] for x in data["fault_cases"])
    assert any(x["case_id"] == "fc360-live-zero-danfoss-guide-2026" for x in data["case_archive"])
    assert any(x["series"] == "MM440" and x["code"] == "F0022" for x in data["case_archive"])
    assert all(x["grade"] in {"A", "B", "C"} for x in data["manuals"] + data["fault_cases"])
    assert all(x["url"].startswith("https://") for x in data["manuals"])
    for item in data["fault_cases"] + data["case_archive"]:
        assert not any(
            key == "source" or key.startswith("source_") or key == "url" or key.startswith("url_")
            for key in item
        )

    manuals = {x.get("title_original", x["title"]): x for x in data["manuals"]}
    assert manuals["ATV630/650 安装手册 EAV64301 V13"]["url"] == "https://www.se.com/cn/zh/download/document/EAV64317/"
    assert manuals["MICROMASTER 440 操作手册"]["url"] == "https://support.industry.siemens.com/cs/attachments/17142454/MM440_OPI_cn.pdf"
    assert manuals["ATV610 安装手册 EAV64381"]["url"] == "https://www.se.com/cn/zh/download/document/EAV64386/"
    assert manuals["ATV610 编程手册 EAV64387 V09"]["url"] == "https://www.se.com/cn/zh/download/document/EAV64393/"
    assert manuals["SINAMICS G120C 操作说明书"]["url"] == "https://support.industry.siemens.com/cs/attachments/109744756/G120C_FSD_F_cmpct_op_instr_1116_zh-CHS.pdf"
    assert manuals["SINAMICS G120C 操作说明书"]["url"].endswith("G120C_FSD_F_cmpct_op_instr_1116_zh-CHS.pdf")
    assert manuals["ACS880 Primary Control Program Firmware Manual"]["url"] == "https://new.abb.com/drives/zh?country=CN"
    assert "3AXD50000009105" in manuals["ACS880 Primary Control Program Firmware Manual"]["url_note"]
    assert manuals["PowerFlex 750-Series AC Drives Programming Manual 750-PM001"]["url"] == "https://www.rockwellautomation.com.cn/support/documentation/literature-library.html"
    assert "750-PM001" in manuals["PowerFlex 750-Series AC Drives Programming Manual 750-PM001"]["url_note"]
    assert manuals["汇川官方资料下载入口（含MD520快速安装与调试手册）"]["url"] == "https://www.inovance.com/product/details?productId=320"
    assert manuals["Goodrive200A VFD Operation Manual V2.9"]["url"] == "https://www.invt.com.cn/product-detail-1013-27.html"
    assert "英威腾" in manuals["Goodrive200A VFD Operation Manual V2.9"]["title"]
    assert "PowerFlex 750 系列" in manuals["PowerFlex 750-Series AC Drives Programming Manual 750-PM001"]["title"]
    assert "PowerFlex 6000G 中压变频器" in manuals["PowerFlex 6000G Medium Voltage VFD User Manual 6000-UM002H-EN-P（2024-08官方PDF）"]["title"]
    assert all(any("\u3400" <= ch <= "\u9fff" for ch in item["title"]) for item in data["manuals"])
    visible_case_text = []
    for item in data["fault_cases"] + data["case_archive"]:
        for key in ("code_label", "title", "symptom", "note", "notes", "finding", "repair", "verification"):
            if isinstance(item.get(key), str):
                visible_case_text.append(item[key])
        for key in ("possible_causes", "checks"):
            visible_case_text.extend(x for x in item.get(key, []) if isinstance(x, str))
    untranslated_phrases = (
        "Inverter Overtemperature", "Inverter I2t", "Motor Overtemperature",
        "DC link overvoltage", "DC link undervoltage", "DC not charged",
        "Live zero error", "No motor", "U phase loss", "V phase loss", "W phase loss",
        "System Fault", "Power Cell Fault", "Operating Instructions", "Operating Guide",
        "Warning and Alarm Code List", "Earth (ground) fault", "Earth leakage",
        "Troubleshooting Guide", "Firmware Manual", "Primary Control Program",
    )
    for text_value in visible_case_text:
        for phrase in untranslated_phrases:
            assert phrase.lower() not in text_value.lower(), {"phrase": phrase, "text": text_value}


    archive = {x["case_id"]: x for x in data["case_archive"]}
    assert archive["fc360-live-zero-danfoss-guide-2026"]["title"]
    assert archive["fc360-live-zero-danfoss-guide-2026"]["symptom"]
    assert manuals["PowerFlex 7000中压变频器故障排查指南 7000-TG002"]["url"] == "https://www.rockwellautomation.com.cn/support/documentation/literature-library.html"
    assert "7000-TG002" in manuals["PowerFlex 7000中压变频器故障排查指南 7000-TG002"]["url_note"]
    assert manuals["ATV630/650 安装手册 EAV64301 V13"]["url_label"].startswith("打开厂家中文版")
    assert manuals["PowerFlex 6000G Medium Voltage VFD User Manual 6000-UM002H-EN-P（2024-08官方PDF）"]["url"] == "https://www.rockwellautomation.com.cn/support/documentation/literature-library.html"
    assert "6000-UM002" in manuals["PowerFlex 6000G Medium Voltage VFD User Manual 6000-UM002H-EN-P（2024-08官方PDF）"]["url_note"]
    assert all(
        item["url"] == "https://support.industry.siemens.com/cs/cn/zh/"
        for item in manuals.values()
        if "GH180" in " ".join(item["models"])
    )
    for item in data["manuals"]:
        assert not any(locale in item["url"] for locale in ("/us/en/", "/my/en/", "/in/en/"))
    exposed_urls = [item["url"] for item in data["manuals"]]
    english_markers = ("/en/", "/en-us/", "/en-gb/", "/fr/", "/de/", "_en_", "-en-", "english", "manualslib.com", "runanauto.com", "deec.vn")
    for url in exposed_urls:
        assert not any(marker in url.lower() for marker in english_markers), url


def test_drive_ui_hides_manufacturer_tab_and_external_case_links(client):
    html = client.get("/").text
    assert 'data-drive-tab="cases"' in html
    assert 'data-drive-tab="archive"' in html
    assert 'data-drive-tab="manuals"' not in html

    render_start = html.index("function driveRender()")
    render_end = html.index("function openDriveMode()", render_start)
    drive_renderer = html[render_start:render_end]
    assert "item.source" not in drive_renderer
    assert "item.url" not in drive_renderer
    assert "driveSource" not in drive_renderer


def test_admin_manual_catalog_uses_chinese_links_and_titles():
    from app.routes_docs import admin_catalog

    items = admin_catalog()
    assert items
    by_series_title = {item["title"]: item for item in items}
    assert any(
        item["url"] == "https://www.se.com/cn/zh/download/document/EAV64324/"
        for item in items if "ATV600" in item["series"]
    )
    assert any(
        item["url"] == "https://www.se.com/cn/zh/download/document/NHA80762/"
        for item in items if "ATV900" in item["series"]
    )
    assert any(
        item["url"] == "https://www.invt.com.cn/product-detail-1013-27.html"
        for item in items if item["series"] == "GD200A"
    )
    assert any(
        item["url"] == "https://www.rockwellautomation.com.cn/support/documentation/literature-library.html"
        for item in items if "PowerFlex" in item["series"]
    )
    exposed_urls = [item["url"] for item in items]
    english_markers = ("/en/", "/en-us/", "/en-gb/", "/fr/", "/de/", "_en_", "-en-", "english", "manualslib.com", "runanauto.com", "deec.vn")
    for url in exposed_urls:
        assert not any(marker in url.lower() for marker in english_markers), url
    title_english_markers = ("operation manual", "programming manual", "reference manual", "troubleshooting guide", "firmware manual", "inovance europe", "rockwell automation")
    for item in items:
        assert not any(marker in item["title"].lower() for marker in title_english_markers), item["title"]


def test_field_modules_are_moved_into_the_toolbox(client):
    home = client.get("/").text
    toolbox = client.get("/tools.html").text
    nav = home.split('<section class="portal-nav"', 1)[1].split("</section>", 1)[0]

    assert 'id="modeFault"' in nav
    assert 'id="modeDraw"' in nav
    assert 'id="modeDrive"' not in nav
    assert 'id="modeFlow"' not in nav
    assert 'id="modePlan"' not in nav

    assert 'href="/?m=drive&amp;from=tools"' in toolbox
    assert 'href="/?m=flow&amp;from=tools"' in toolbox
    assert 'href="/?m=plan&amp;from=tools"' in toolbox
    assert 'id="driveForm"' in home
    assert "/api/drive-research" in home


def test_sw_caches_field_research_api_and_bumps_shell_version(client):
    sw = client.get("/sw.js").text
    assert 'fa-shell-v4' in sw
    assert '"/api/drive-research"' in sw


def test_diagnose_note_keeps_unindexed_dotted_subcode_for_public_case_search(client):
    from app.deps import settings, store
    from app.public_cases import seed_public_cases

    seed_public_cases(store, settings.data_dir)
    response = client.post(
        "/api/diagnose",
        data={"series": "MD520", "note": "MD520 故障代码：E002.1"},
    )
    data = response.json()
    assert response.status_code == 200
    assert data["codes"] == ["E002.1"]
    assert any(
        item["series"] == "MD520" and "E002.1" in item["snippet"]
        for item in data["notes"]
    ), {"notes": data["notes"], "warnings": data["warnings"]}


def test_diagnose_photo_keeps_unindexed_dotted_subcode_from_vision(client, monkeypatch):
    from app import routes_public
    from app.deps import settings, store
    from app.public_cases import seed_public_cases

    seed_public_cases(store, settings.data_dir)

    class FakeVision:
        can_see = True
        enabled = False

        async def chat(self, *args, **kwargs):
            return '{"codes":["E002.1"],"brand_series":"MD520","description":"MD520 面板显示 E002.1"}'

    monkeypatch.setattr(routes_public, "llm", FakeVision())
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(buf, "PNG")
    response = client.post(
        "/api/diagnose",
        data={"series": "MD520"},
        files={"image": ("panel.png", buf.getvalue(), "image/png")},
    )
    data = response.json()
    assert response.status_code == 200
    assert data["codes"] == ["E002.1"]
    assert any(
        item["series"] == "MD520" and "E002.1" in item["snippet"]
        for item in data["notes"]
    ), {"notes": data["notes"], "warnings": data["warnings"]}


def test_diagnose_preserves_codes_separated_by_chinese_enumeration(client):
    from app.deps import settings, store
    from app.public_cases import seed_public_cases

    seed_public_cases(store, settings.data_dir)
    data = client.post(
        "/api/diagnose",
        data={"code": "OCF、F0022", "series": "MM440"},
    ).json()

    assert data["codes"] == ["OCF", "F0022"]
    assert data["series"] == "MM440"
    assert any(
        item["series"] == "MM440" and "F0022" in item["snippet"]
        for item in data["notes"]
    ), {"notes": data["notes"], "warnings": data["warnings"]}


def test_diagnose_reports_cross_brand_duplicate_code_without_model_selection(client, monkeypatch):
    from app import routes_public
    from app.kb import Entry

    abb = Entry("ACS880", "OCF", "输出过电流", "加速中过流", "延长加速时间", "", "", brand="ABB")
    ab = Entry("PowerFlex 755", "OCF", "输出过电流", "电缆对地短路", "检查绝缘", "", "", brand="AB")

    def fake_lookup(code, series=None, strict=False):
        return [abb, ab] if code == "OCF" and not series else []

    monkeypatch.setattr(routes_public.kb, "lookup", fake_lookup)
    response = client.post("/api/diagnose", data={"code": "OCF"})
    assert response.status_code == 200
    data = response.json()
    assert data["ambiguous_codes"] == [{
        "code": "OCF",
        "candidates": [
            {"brand": "AB", "series": "PowerFlex 755"},
            {"brand": "ABB", "series": "ACS880"},
        ],
    }]
    assert any("请核对设备铭牌" in warning for warning in data["warnings"])

def test_main_page_layout_has_legacy_fallbacks(client):
    html = client.get("/").text
    style = html.split("<style>", 1)[1].split("</style>", 1)[0]
    script = html.split("<script>", 2)[-1].split("</script>", 1)[0]

    # Avoid CSS Grid: older browsers should still get a predictable two-column layout.
    assert "display: grid" not in style
    assert "grid-template-columns" not in style
    assert "grid-column:" not in style
    assert "@supports (display:flex)" in style
    assert ".nogap .btns" in style

    # Keep a plain-color declaration before every CSS-variable-driven declaration.
    assert "background: #ffffff; background: var(--card)" in style
    assert "color: #1b2430; color: var(--text)" in style

    # Old browsers without these Web APIs should use the local compatibility layer.
    assert "function LegacyPromise" in script
    assert "window.fetch = function" in script
    assert "Element.prototype.closest" in script
    assert "window.URLSearchParams = function" in script
    assert "HTMLCanvasElement.prototype.toBlob" in script

def test_tools_page_layout_has_legacy_fallbacks(client):
    html = client.get("/tools.html").text
    style = html.split("<style>", 1)[1].split("</style>", 1)[0]

    assert "display: grid" not in style
    assert "grid-template-columns" not in style
    assert ".row2 > label" in style
    assert ".tabs button" in style
    assert "@supports (display:flex)" in style
    assert "background: #f3f5f8; background: var(--bg)" in style
