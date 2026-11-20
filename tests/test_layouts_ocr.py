"""Regression tests: manual layouts the rule extractor must keep handling, review warnings, OCR and the page viewer."""
import io
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import extract as ex
from app import main, ocr
from tests.test_extract import pages
from tests.test_extract_api import H, wait_job

# ------------------------------------------------------------------ layouts
ABB_CAPS = pages(
    "Fault tracing\nCauses and corrective actions are listed for each fault code.\n"
    "2310 OVERCURRENT Output current has exceeded the internal fault limit. Check motor load and motor cable.\n"
    "2330 EARTH LEAKAGE Total earth leakage current is too high. Check motor cable insulation. Fault reset.\n"
    "3210 DC OVERVOLTAGE Intermediate circuit DC voltage is too high. Check the deceleration time.\n"
    "3220 DC UNDERVOLTAGE Intermediate DC voltage is too low. Check the supply fuses.\n"
    "4210 IGBT OVERTEMP Drive IGBT temperature is excessive. Check ambient conditions and fan.\n"
    "7121 MOTOR STALL Motor is operating in stall region. Reduce the load."
)
INOVANCE_CN = pages(
    "故障诊断与对策\nErr02 加速过电流 加速时间太短；负载过大。 延长加速时间；检查电机负载。\n"
    "Err05 加速过电压 输入电压偏高；加速时间太短。 检查输入电压；延长加速时间。\n"
    "Err09 欠电压故障 电源电压过低；输入缺相。 检查电源电压；检查进线熔断器。\n"
    "Err14 模块过热 环境温度过高；风扇损坏。 清理风道；更换风扇。\n"
)
SIEMENS_POWER_ON = pages(
    "Faults and alarms\nF30001 Power unit: Overcurrent\nReaction: OFF2\nAcknowledge: POWER ON\nCause:\nThe power unit has detected an overcurrent.\nRemedy:\n- check the motor data.\n"
    "F30002 DC link overvoltage\nReaction: OFF2\nAcknowledge: IMMEDIATELY\nCause:\nDC link voltage too high.\nRemedy:\n- increase the ramp-down time.\n"
    "F30003 DC link undervoltage\nReaction: OFF2\nAcknowledge: IMMEDIATELY\nCause:\nLine supply too low.\nRemedy:\n- check the line supply.\n"
)
DELTA_LABELS = pages(
    "Fault codes\nocA Over-current during acceleration\nDescription: Output current exceeds 2.4 times the rated current.\nCorrective Actions: Check the motor insulation.\n"
    "ocd Over-current during deceleration\nDescription: Output current exceeds 2.4 times the rated current.\nCorrective Actions: Increase the deceleration time.\n"
    "ocn Over-current during constant speed\nDescription: Output current exceeds 2.4 times the rated current.\nCorrective Actions: Check the load.\n"
    "ovA Over-voltage during acceleration\nDescription: DC bus voltage exceeds the limit.\nCorrective Actions: Check the input voltage.\n"
)


def parse(pg):
    style, wanted = ex.locate_pages(pg)
    return {i["code"]: i for i in ex.parse_rules(pg, style, wanted)}


def test_abb_caps_names_and_split():
    by = parse(ABB_CAPS)
    assert len(by) == 6
    assert by["2310"]["name"] == "OVERCURRENT" and "internal fault limit" in by["2310"]["cause"]
    assert by["2310"]["remedy"] == "Check motor load and motor cable."
    assert by["2330"]["name"] == "EARTH LEAKAGE" and by["2330"]["remedy"].endswith("Fault reset.")
    assert by["4210"]["name"] == "IGBT OVERTEMP"
    assert all(i["confidence"] == "high" and not i["warn"] for i in by.values())


def test_chinese_inline_rows():
    by = parse(INOVANCE_CN)
    assert {"Err02", "Err05", "Err09", "Err14"} <= set(by)
    assert by["Err02"]["name"] == "加速过电流" and by["Err02"]["cause"] == "加速时间太短；负载过大。"
    assert by["Err02"]["remedy"] == "延长加速时间；检查电机负载。"
    assert by["Err14"]["name"] == "模块过热" and by["Err14"]["remedy"].startswith("清理风道")


def test_siemens_info_lines_leave_the_name_and_set_the_reset():
    by = parse(SIEMENS_POWER_ON)
    assert by["F30001"]["name"] == "Power unit: Overcurrent"  # no "Reaction: OFF2 Acknowledge: ..." in the name
    assert by["F30001"]["reset"] == "power" and by["F30002"]["reset"] == ""
    assert by["F30002"]["cause"] == "DC link voltage too high." and by["F30002"]["remedy"] == "- increase the ramp-down time."


def test_labelled_table_rows():
    by = parse(DELTA_LABELS)
    assert by["ocA"]["name"] == "Over-current during acceleration"
    assert by["ocd"]["remedy"] == "Increase the deceleration time."


def test_review_warnings():
    long_line = "x" * 10
    item = {"name": "A" * 120, "cause": "", "remedy": "", "code": "E1"}
    w = ex.quality_warnings(item)
    assert any("名称很长" in x for x in w) and any("没有读到原因和处理办法" in x for x in w)
    assert ex.quality_warnings({"name": "过电流", "cause": "负载大", "remedy": "减载", "code": "E1"}) == []
    assert any("没有读到处理办法" in x for x in ex.quality_warnings({"name": "过电流", "cause": "负载大", "remedy": "", "code": "E1"}))
    assert any("乱码" in x for x in ex.quality_warnings({"name": " abc", "cause": "x", "remedy": "y", "code": "E1"}))
    assert long_line


def test_unsplittable_row_is_marked_low():
    # distinct lines (identical ones would be dropped as running headers)
    rows = "".join(f"E{n:02d} " + " ".join(f"{chr(97 + n)}{chr(97 + k)}word" for k in range(30)) + "\n" for n in range(1, 6))
    items = ex.parse_rules(pages("Faults\n" + rows), "prefix_num", [1])
    assert len(items) == 5 and all(i["confidence"] == "low" and any("很长" in w for w in i["warn"]) for i in items)


def test_lower_case_codes_need_a_title_after_them():
    prose = pages("note the following\nand then the drive stops\nuse the manual\nover time it heats up\nwith care")
    assert ex._page_hits(prose[0]["text"])["alpha"] == []
    assert ex._styled("ocd Over-current during deceleration", "alpha") == "ocd"
    assert ex._styled("ocd over-current during deceleration", "alpha") is None
    assert ex._styled("and Then the", "alpha") is None


def test_ocr_tidy():
    assert ocr._tidy("可能原因 : 加速 时间 太短 ; 负载 过大。") == "可能原因：加速时间太短；负载过大。"
    assert ocr._tidy("Err02 OC1  accel\n\n\n\nnext") == "Err02 OC1 accel\n\nnext"


# ------------------------------------------------------------------ OCR + page viewer
_FONTS = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]
_FONT = next((f for f in _FONTS if Path(f).is_file()), "")
needs_ocr = pytest.mark.skipif(
    not (shutil.which("tesseract") and ocr.can_render() and _FONT), reason="needs tesseract (chi_sim), pypdfium2 and a CJK font"
)


def scan_pdf() -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.truetype(_FONT, 34)

    def page(lines):
        img = Image.new("RGB", (1240, 1754), "white")
        d, y = ImageDraw.Draw(img), 120
        for ln in lines:
            d.text((100, y), ln, font=font, fill="black")
            y += 62
        return img

    p1 = page(["故障诊断", "本章列出变频器的故障代码、可能原因和处理办法。"])
    p2 = page([
        "Err02 加速过电流", "可能原因：加速时间太短；负载过大。", "处理办法：延长加速时间；检查电机负载。",
        "Err05 加速过电压", "可能原因：输入电压偏高；加速时间太短。", "处理办法：检查输入电压；延长加速时间。",
        "Err14 模块过热", "可能原因：环境温度过高；风扇损坏。", "处理办法：清理风道；更换风扇。",
    ])
    buf = io.BytesIO()
    p1.save(buf, "PDF", resolution=150, save_all=True, append_images=[p2])
    return buf.getvalue()


@pytest.fixture()
def client():
    main._hits.clear()
    with TestClient(main.app) as c:
        yield c


@needs_ocr
def test_scanned_pdf_is_read_by_ocr_and_extracted(client):
    r = client.post(
        "/api/admin/docs", headers=H,
        data={"title": "汇川_MD500_手册", "kind": "manual", "auto_extract": "true"},
        files=[("files", ("scan.pdf", scan_pdf(), "application/pdf"))],
    )
    assert r.status_code == 200, r.text
    doc = r.json()["doc"]["id"]
    assert any("OCR" in w for w in r.json()["warnings"])
    assert main.store.get_doc(doc)["files"][0]["scanned"] is True
    # the OCR job finishes, then the fault table is looked for
    deadline = time.time() + 60
    while time.time() < deadline:
        jobs = client.get("/api/admin/import-jobs", headers=H).json()
        if any(j["title"].startswith("OCR") and j["state"] != "running" for j in jobs) and any(
            j["title"].startswith("提取") and j["state"] != "running" for j in jobs
        ):
            break
        time.sleep(0.3)
    f = main.store.get_doc(doc)["files"][0]
    assert f["ocr"] and f["ocr_pages"] == 2 and not f["scanned"]
    cands = {c["code"]: c for c in client.get("/api/admin/candidates", headers=H).json()}
    assert {"Err02", "Err05", "Err14"} <= {k for k in cands}, cands.keys()
    c = cands["Err02"]
    assert "加速过电流" in c["name"] and "加速时间" in c["cause"] and "延长加速时间" in c["remedy"]
    assert c["confidence"] != "high" and any("OCR" in w for w in c["warn"])  # review asks for a check against the page
    # the page viewer: text the program read, and the page as a picture
    page = client.get(f"/api/admin/docs/{doc}/page/2", headers=H).json()
    assert page["ocr"] and "Err02" in page["text"] and page["pdf"] and page["image"]
    img = client.get(f"/api/admin/docs/{doc}/page/2/image", headers=H)
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg" and img.content[:2] == b"\xff\xd8"
    # searchable now
    assert client.post("/api/diagnose", data={"note": "加速过电压 输入电压偏高"}).status_code == 200


@needs_ocr
def test_ocr_endpoint_for_existing_scan_and_nothing_to_do(client):
    doc = client.post(
        "/api/admin/docs", headers=H, data={"title": "scan manual", "kind": "manual", "auto_extract": "false"},
        files=[("files", ("scan.pdf", scan_pdf(), "application/pdf"))],
    ).json()["doc"]["id"]
    time.sleep(0.5)
    deadline = time.time() + 60
    while time.time() < deadline and main.store.blank_pages(doc):
        time.sleep(0.3)
    assert not main.store.blank_pages(doc)
    r = client.post(f"/api/admin/docs/{doc}/ocr", headers=H)
    assert r.status_code == 400 and "没有需要识别" in r.json()["detail"]


def test_page_viewer_errors(client):
    assert client.get("/api/admin/docs/nope/page/1", headers=H).status_code == 404
    doc = client.post("/api/admin/docs", headers=H, data={"title": "t", "kind": "note", "text": "hello", "auto_extract": "false"}).json()["doc"]["id"]
    assert client.get(f"/api/admin/docs/{doc}/page/1/image", headers=H).status_code == 404
    assert client.get(f"/api/admin/docs/{doc}/page/1").status_code in (401, 403)


def test_ocr_endpoint_without_engine(client, monkeypatch):
    monkeypatch.setattr(ocr, "status", lambda: {"engine": "", "pdf": False, "images": False, "chinese": False, "image_preview": False})
    doc = client.post("/api/admin/docs", headers=H, data={"title": "t", "kind": "manual", "text": "x", "auto_extract": "false"}).json()["doc"]["id"]
    r = client.post(f"/api/admin/docs/{doc}/ocr", headers=H)
    assert r.status_code == 400 and "没有安装 OCR" in r.json()["detail"]
