import pytest

from app import extract as ex

FILLER = "本章介绍变频器的诊断功能。" * 3


def pages(*texts):
    return [{"page": i, "text": t} for i, t in enumerate(texts, 1)]


SCHNEIDER_CN = pages(
    "目录\n第一章 安全信息\n第二章 安装",
    "故障代码\nOCF 过电流\n可能原因：惯量或负载过高；机械堵塞。\n解决措施：检查电机参数；减小电流限幅。\n"
    "SCF1 电机短路\n可能原因：输出相间短路。\n解决措施：检查电缆和电机绝缘；需要断电重启。\n"
    "OBF 直流总线过压\n可能原因：减速时间太短。\n解决措施：延长减速时间。\n"
    "OHF 设备过热\n可能原因：环境温度过高。\n解决措施：检查风扇。\n",
    "InF9 内部错误9\n可能原因：电流测量电路出错。\n解决措施：请与代表联系。\n"
    "USF 欠压\n可能原因：电源电压低。\n解决措施：检查电源。\n"
    "OLF 电机过载\n可能原因：电机电流过高。\n解决措施：检查负载。\n故障说明请参阅附录。\n",
    "附录 参数表\nACC 加速时间\nDEC 减速时间",
)

ABB_STYLE = pages(
    "Fault tracing\nThis chapter lists the fault messages. Cause and what to do are given for each fault.\n"
    "2310 Overcurrent Output current has exceeded internal fault limit. Check motor load and motor cable.\n"
    "2330 Earth leakage Total earth leakage current. Check motor cable insulation.\n"
    "2381 Motor overload The motor model has detected overload. Check the load. Fault reset.\n"
    "3210 DC link overvoltage Intermediate circuit DC voltage too high. Check the deceleration time.\n"
    "3220 DC link undervoltage Intermediate DC voltage too low. Check the supply fuses.\n"
    "4210 IGBT overtemperature Drive IGBT temperature is excessive. Check ambient conditions and fan.\n"
    "7121 Motor stall Motor is operating in stall region. Check motor load.",
)

SIEMENS_STYLE = pages(
    "Faults and alarms\nF07801 Drive: Motor overcurrent\nReaction: OFF2\nAcknowledge: IMMEDIATELY\nCause:\nThe permissible limit value was exceeded.\n"
    "Remedy:\n- check the motor data.\n- check the cable.\n"
    "F30002 DC link voltage overvoltage\nCause:\nThe DC link voltage has exceeded the threshold.\nRemedy:\n- increase the ramp-down time.\n"
    "F30003 DC link voltage undervoltage\nCause:\nThe line supply voltage is too low.\nRemedy:\n- check the line supply.\n"
    "A07805 Drive: Power unit overload I2t\nCause:\nAlarm.\nRemedy:\n- reduce the load.\n",
)

MITSUBISHI_STYLE = pages(
    "Error list. Faults and corrective action\nE.OC1 Overcurrent trip during acceleration\nCause: Acceleration time too short.\nCorrective action: Increase the acceleration time.\n"
    "E.OC2 Overcurrent trip during constant speed\nCause: Sudden load change.\nCorrective action: Check the load.\n"
    "E.OV1 Regenerative overvoltage trip during acceleration\nCause: Acceleration too fast.\nCorrective action: Lengthen the time.\n"
    "E.THT Inverter overload trip\nCause: Load too heavy.\nCorrective action: Reduce the load.\n",
)


def test_detect_full_drive_model_suffixes_and_siemens_mm440():
    assert ex.guess_brand("ACS880-01") == "ABB"
    assert ex.guess_brand("ATV630HD15N4") == "施耐德"
    assert ex.guess_brand("MM440") == "西门子"

    assert ex.detect_brand_series("ACS880-01_manual.pdf", [])[0:2] == ("ABB", "ACS880")
    assert ex.detect_brand_series("ATV630HD15N4_manual.pdf", [])[0:2] == ("施耐德", "ATV630")
    assert ex.detect_brand_series("MM440_manual.pdf", [])[0:2] == ("西门子", "MM440")


def test_detect_brand_and_series():
    assert ex.detect_brand_series("ABB_ACS580_firmware_manual.pdf", [])[0] == "ABB"
    assert ex.detect_brand_series("ABB_ACS580_firmware_manual.pdf", [])[1] == "ACS580"
    b, s = ex.detect_brand_series("manual.pdf", pages("Danfoss VLT FC 302 Programming Guide", "FC 302 ..."))
    assert b == "丹佛斯" and s == "FC302"
    assert ex.detect_brand_series("SINAMICS_G120_list_manual.pdf", [])[:2] == ("西门子", "G120")
    assert ex.detect_brand_series("random.pdf", pages("hello world"))[0] == ""


def test_detect_brand_series_does_not_guess_between_multiple_models():
    # Both brands and both model families are explicitly present in the filename.
    assert ex.detect_brand_series("ABB_ACS880_SIEMENS_G120_manual.pdf", []) == ("", "")

    # Filename evidence is stronger than incidental references in the manual text.
    brand, series = ex.detect_brand_series(
        "ABB_ACS880_manual.pdf",
        pages("Compatibility note: Siemens G120 may be used in another installation."),
    )
    assert (brand, series) == ("ABB", "ACS880")


def test_brand_acronym_must_be_a_whole_token():
    assert ex.detect_brand_series("crabbed_notes.pdf", pages("grabber operation"))[0] == ""


def test_detect_siemens_g120c_and_gh180_exact_families():
    assert ex.detect_brand_series("SINAMICS_G120C_manual.pdf", [])[0:2] == ("西门子", "G120C")
    assert ex.detect_brand_series("SINAMICS_GH180_6SR5_manual.pdf", [])[0:2] == (
        "西门子", "SINAMICSGH1806SR5"
    )


def test_locate_and_parse_schneider_cn():
    style, pg = ex.locate_pages(SCHNEIDER_CN)
    assert style == "alpha" and set(pg) >= {2, 3}
    assert 4 not in pg and 1 not in pg  # parameter table / contents are not fault pages
    items = ex.parse_rules(SCHNEIDER_CN, style, pg)
    by = {i["code"]: i for i in items}
    assert {"OCF", "SCF1", "OBF", "OHF", "InF9", "USF", "OLF"} <= set(by)
    assert by["OCF"]["name"] == "过电流" and "负载过高" in by["OCF"]["cause"] and "减小电流限幅" in by["OCF"]["remedy"]
    assert by["OCF"]["confidence"] == "high"
    assert by["SCF1"]["reset"] == "power"
    assert "ACC" not in by and "DEC" not in by


def test_abb_numeric_codes():
    style, pg = ex.locate_pages(ABB_STYLE)
    assert style == "number" and pg == [1]
    by = {i["code"]: i for i in ex.parse_rules(ABB_STYLE, style, pg)}
    assert len(by) == 7 and "Overcurrent" in by["2310"]["name"] and "motor cable" in by["2310"]["remedy"] and by["2310"]["name"] == "Overcurrent"


def test_siemens_labels():
    style, pg = ex.locate_pages(SIEMENS_STYLE)
    assert style == "prefix_num"
    by = {i["code"]: i for i in ex.parse_rules(SIEMENS_STYLE, style, pg)}
    assert {"F07801", "F30002", "F30003", "A07805"} <= set(by)
    assert "permissible limit" in by["F07801"]["cause"] and "check the motor data" in by["F07801"]["remedy"]
    assert by["F07801"]["confidence"] == "high"


def test_mitsubishi_dot_codes():
    style, pg = ex.locate_pages(MITSUBISHI_STYLE)
    assert style == "dot"
    by = {i["code"]: i for i in ex.parse_rules(MITSUBISHI_STYLE, style, pg)}
    assert {"E.OC1", "E.OC2", "E.OV1", "E.THT"} <= set(by)
    assert by["E.OC1"]["remedy"].startswith("Increase the acceleration time")


def test_manual_page_range_overrides_detection():
    style, pg = ex.locate_pages(SCHNEIDER_CN, 3, 3)
    assert pg == [3]


def test_no_fault_table():
    assert ex.locate_pages(pages("Introduction text only.", "Parameters: ACC DEC LOW HIGH")) == ("", [])


def test_running_headers_removed():
    pgs = [{"page": i, "text": f"ATV Programming Manual\nPage {i}\n" + body.split("\n", 1)[1]} for i, body in enumerate(
        [SCHNEIDER_CN[1]["text"], SCHNEIDER_CN[2]["text"], SCHNEIDER_CN[1]["text"], SCHNEIDER_CN[2]["text"]], 1)]
    items = ex.parse_rules(pgs, "alpha", [1, 2, 3, 4])
    assert all("Programming Manual" not in i["remedy"] and "Page" not in i["remedy"] for i in items)


def test_llm_output_must_be_on_the_page():
    text = SCHNEIDER_CN[1]["text"]
    raw = [
        {"code": "OCF", "name": "过电流", "cause": "惯量或负载过高", "remedy": "检查电机参数", "reset": ""},
        {"code": "XYZ9", "name": "编造的故障", "cause": "不存在", "remedy": "无", "reset": ""},
        {"code": "SCF1", "name": "电机短路", "cause": "火星人入侵导致卫星信号干扰", "remedy": "更换地球", "reset": "power"},
        "not a dict",
    ]
    out = {o["code"]: o for o in ex.verify_llm_entries(raw, 2, text)}
    assert "XYZ9" not in out
    assert out["OCF"]["confidence"] == "high"
    assert out["SCF1"]["confidence"] in ("low", "medium")  # code is on the page, but the text is not supported


def test_candidates_roundtrip(tmp_path):
    c = ex.Candidates(tmp_path)
    new = c.replace_for_doc("d1", [{"code": "A1", "name": "x"}, {"code": "A2", "name": "y"}], {"series": "S", "brand": "B"})
    assert len(new) == 2 and c.count() == 2
    c.update(new[0]["id"], {"name": "改名"})
    assert ex.Candidates(tmp_path).list("d1")[0]["name"] == "改名"  # persisted
    c.replace_for_doc("d1", [{"code": "A3"}], {})
    assert [x["code"] for x in c.list()] == ["A3"]
    assert len(c.pop(doc_id="d1")) == 1 and c.count() == 0
