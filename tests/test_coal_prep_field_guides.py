from __future__ import annotations

import json
from pathlib import Path

from app.flows import BUILTIN_FILES, parse


ROOT = Path(__file__).resolve().parents[1]


def _flow_map():
    rows = []
    for filename in BUILTIN_FILES:
        source = (ROOT / "data" / "flows" / filename).read_text(encoding="utf-8")
        rows.extend(parse(source))
    return {row["title"]: row for row in rows}


def test_all_builtin_flows_parse_and_new_field_guides_are_searchable():
    flows = _flow_map()
    expected = {
        "普通V/F变频器首次调试与恢复运行",
        "变频器端子启停控制接线：二线制与三线制",
        "4-20mA频率给定接线与信号排查",
        "变频器继电器运行/故障反馈接线到PLC",
        "现场在用品牌变频器端子与手册索引",
        "变频器跳闸现场应急处理",
        "变频柜粉尘潮湿环境巡检",
        "清水离心泵日常启动、停机与变频运行",
        "渣浆泵启动、运行和停机注意事项",
        "皮带运输系统正常启动与停机顺序",
        "皮带机保护动作后的应急处置与复位",
    }
    assert expected.issubset(flows)


def test_common_vfd_diagnostics_do_not_default_to_encoder_or_vector_control():
    flows = _flow_map()
    for title in ("变频器莫名其妙停机或误报警", "电机转速不稳或抖动"):
        flow = flows[title]
        content = json.dumps(flow, ensure_ascii=False)
        assert "编码器" not in content
        assert "矢量控制" not in content
        assert "速度环 PI" not in content


def test_slurry_pump_and_belt_guides_keep_safety_constraints():
    flows = _flow_map()
    slurry = json.dumps(flows["渣浆泵启动、运行和停机注意事项"], ensure_ascii=False)
    belt = json.dumps(flows["皮带机保护动作后的应急处置与复位"], ensure_ascii=False)
    assert "自动睡眠" in slurry
    assert "冲洗" in slurry
    assert "短接" in belt
    assert "新的启动命令" in belt


def test_non_field_si_emens_examples_are_removed_and_internal_repairs_labeled():
    path = ROOT / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    ids = {item["case_id"] for item in cases}
    assert "siemens-mm430-f0003-03" not in ids
    assert "siemens-mm440-f0001-02" not in ids
    assert "siemens-mm440-f0001-06" not in ids
    assert all(item.get("site_priority") for item in cases)
    assert all(item.get("application_tags") for item in cases)
    repair = next(item for item in cases if item["case_id"] == "siemens-mm440-repair-f0001-11kw")
    assert "专业人员检修参考" in repair["notes"]



def test_confirmed_site_drive_fleet_and_model_statuses():
    catalog = json.loads((ROOT / "data" / "drive_models_catalog.json").read_text(encoding="utf-8"))
    equipment = {(item["brand"], item["series"]): item["status"] for item in catalog["equipment"]}
    assert equipment[("施耐德", "ATV610")] == "现场在用"
    assert equipment[("施耐德", "ATV630")] == "现场在用"
    assert equipment[("施耐德", "ATV71")] == "现场在用"
    assert equipment[("施耐德", "ATV930")] == "现场在用"
    assert equipment[("施耐德", "ATV312")] == "现场在用"
    assert equipment[("西门子", "SINAMICS G120C")] == "计划安装"
    assert equipment[("汇川", "MD290")] == "现场在用"
    assert equipment[("汇川", "MD520")] == "现场在用"
    assert equipment[("英威腾", "GD200A")] == "现场在用"
    assert equipment[("ABB", "ACS880")] == "现场在用"
    assert equipment[("Rockwell Automation / AB", "PowerFlex 755")] == "现场在用"
    assert equipment[("AB", "6kV中压变频器（具体系列待补充）")] == "现场在用"
    assert equipment[("南阳卧龙", "6kV中压变频器（具体系列待补充）")] == "现场在用"
    assert equipment[("西门子", "SINAMICS GH180（订货号前缀6SR5502，待完整MLFB核对）")] == "现场在用"
    assert equipment[("丹佛斯", "VLT AutomationDrive FC 360")] == "现场在用"


def test_drive_terminal_reference_covers_all_confirmed_brand_families():
    flow = _flow_map()["现场在用品牌变频器端子与手册索引"]
    content = json.dumps(flow, ensure_ascii=False)
    for name in ("ATV610", "ATV630", "ATV71", "ATV930", "ATV312", "MM440", "G120C", "MD290", "MD520", "GD200A", "FC360", "ACS880", "PowerFlex 755", "GH180"):
        assert name in content
    assert "ACS880" in content
    assert "PowerFlex 755" in content
    assert "6SR5502" in content
    assert "中压" in content



def test_manual_catalog_matches_installed_and_planned_drive_families():
    manuals = json.loads((ROOT / "data" / "manuals_catalog.json").read_text(encoding="utf-8"))
    families = {item["series"] for item in manuals}
    assert {"ATV610", "ATV630", "ATV71", "ATV930", "ATV312", "MM440", "G120C", "MD290", "MD520", "GD200A", "FC360"}.issubset(families)
    assert any(item.get("status") == "计划安装" and item["series"] == "G120C" for item in manuals)
    assert any(item["series"] == "ACS880" and item.get("status") == "现场在用" for item in manuals)
    assert any(item["series"] == "PowerFlex 755" and item.get("status") == "现场在用" for item in manuals)
    assert any(item["series"] == "SINAMICS GH180" and "6SR5502" in item["title"] for item in manuals)
    assert any(item["series"] == "FC360" and "中文快速指南" in item["title"] for item in manuals)


def test_cross_series_abb_and_danfoss_cases_are_not_ranked_as_site_core():
    path = ROOT / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    abb = [item for item in cases if item["brand"] == "ABB"]
    danfoss = [item for item in cases if item["brand"] == "丹佛斯"]
    abb_cross_series = [item for item in abb if item["series"] == "ACS580"]
    abb_field = [item for item in abb if item["series"] == "ACS880"]
    danfoss_cross_series = [item for item in danfoss if item["series"] == "FC302"]
    danfoss_field = [item for item in danfoss if item["series"] == "FC360"]
    assert abb_cross_series and all(item["site_priority"] == "品牌对照参考（现场型号未确认）" for item in abb_cross_series)
    assert abb_field and all(item["site_priority"] != "品牌对照参考（现场型号未确认）" for item in abb_field)
    assert danfoss_cross_series and all(item["site_priority"] == "品牌对照参考（非现场已确认型号）" for item in danfoss_cross_series)
    assert danfoss_field and all(item["site_priority"] != "品牌对照参考（非现场已确认型号）" for item in danfoss_field)


def test_drive_research_index_has_model_specific_sources_and_evidence_grades():
    path = ROOT / "data" / "research" / "coal_prep_drive_research.json"
    research = json.loads(path.read_text(encoding="utf-8"))
    docs = research["manuals"]
    cases = research["fault_cases"]
    assert research["evidence_levels"]["A"]
    assert research["evidence_levels"]["B"]
    assert research["evidence_levels"]["C"]
    all_models = {model for row in docs for model in row["models"]}
    assert any("ATV610" in model for model in all_models)
    assert "ACS880" in all_models
    assert "PowerFlex 755" in all_models
    assert "SINAMICS GH180 6SR5" in all_models
    assert any("卧龙" in model for model in all_models)
    assert any("AB 6kV中压" in model for model in all_models)
    assert all(row["grade"] in {"A", "B", "C"} for row in docs)
    assert all(row["grade"] in {"A", "B", "C"} for row in cases)
    assert all(row["source"].startswith("https://") for row in cases)
    assert any(row["code"] == "A2B3" and "ACS880" in row["models"] for row in cases)
    assert any(row["code"] == "E002.1" and "MD520" in row["models"] for row in cases)
    assert any(row["code"] == "F07801" and "G120C" in row["models"] for row in cases)
    assert any("RMVC" in row["model"] and "公开" in " ".join(row["needed"]) for row in research["collection_gaps"])
    assert any("AB 6kV" in row["model"] for row in research["collection_gaps"])
    assert any("PowerFlex 7000" in model for row in cases for model in row["models"])
    assert any("PowerFlex 6000" in model for row in docs for model in row["models"])
    assert any("PowerFlex 6000G" in model for row in cases for model in row["models"])


def test_new_drive_fault_guidance_is_searchable_and_source_attributed():
    path = ROOT / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    indexed = {item["case_id"]: item for item in cases}
    expected = {
        "atv312-ocf-manufacturer-faq-2026",
        "atv312-olf-manufacturer-faq-2026",
        "mm440-f0003-manufacturer-guidance-2026",
        "g120c-f07801-manufacturer-manual-2026",
        "gd200a-oc1-invt-manual-2026",
        "md520-e0021-service-faq-2026",
        "acs880-a2b3-abb-fw-manual-2026",
        "pf755-fault-12-hardware-overcurrent-manual-2026",
        "pf755-fault-13-ground-fault-manual-2026",
        "fc360-live-zero-danfoss-guide-2026",
        "md290-err06-deceleration-overvoltage-guide",
        "md290-err07-constant-speed-overvoltage-guide",
        "md520-e0051-bus-overvoltage-reference",
        "gh180-belt-dual-drive-loadshare-community-2026",
    }
    assert expected.issubset(indexed)
    assert all(indexed[key]["source_url"].startswith("https://") for key in expected)
    assert indexed["md520-e0021-service-faq-2026"]["evidence_grade"] == "A"
    assert indexed["md520-e0051-bus-overvoltage-reference"]["evidence_grade"] == "A"
    assert indexed["gh180-belt-dual-drive-loadshare-community-2026"]["evidence_grade"] == "C"
    assert indexed["fc360-live-zero-danfoss-guide-2026"]["evidence_grade"] == "A"
    assert indexed["pf755-fault-12-hardware-overcurrent-manual-2026"]["evidence_grade"] == "A"
    assert indexed["pf755-fault-13-ground-fault-manual-2026"]["evidence_grade"] == "A"
    assert indexed["md290-err06-deceleration-overvoltage-guide"]["evidence_grade"] == "C"
    assert indexed["md290-err07-constant-speed-overvoltage-guide"]["evidence_grade"] == "C"
    assert indexed["g120c-f07801-manufacturer-manual-2026"]["site_priority"] == "计划投运参考"

def test_gd200a_stage_specific_fault_guidance_uses_separate_codes():
    path = ROOT / "data" / "research" / "coal_prep_drive_research.json"
    research = json.loads(path.read_text(encoding="utf-8"))
    rows = [row for row in research["fault_cases"] if "GD200A" in row["models"]]
    by_code = {row["code"]: row for row in rows}

    expected_stages = {
        "OC1": "加速",
        "OC2": "减速",
        "OC3": "恒速运行",
        "OV1": "加速",
        "OV2": "减速",
        "OV3": "恒速运行",
        "UV": "运行/供电异常",
        "OL1": "连续运行/负载过重",
        "OL2": "加速/重载",
    }
    assert set(expected_stages) <= set(by_code)
    assert not any("/" in row["code"] for row in rows)
    for code, stage in expected_stages.items():
        row = by_code[code]
        assert row["stage"] == stage
        assert row["grade"] == "A"
        assert row["source"] == "https://www.invt.com/uploads/file1/20260415/GD200A-Manual_EN_V2.9.pdf"
        assert code in row["title"]
        assert row["symptom"]

    # The three overcurrent codes describe different operating stages and
    # must not leak each other's code labels or stage-specific diagnosis.
    for code, other_codes in {
        "OC1": ("OC2", "OC3"),
        "OC2": ("OC1", "OC3"),
        "OC3": ("OC1", "OC2"),
        "OV1": ("OV2", "OV3"),
        "OV2": ("OV1", "OV3"),
        "OV3": ("OV1", "OV2"),
    }.items():
        searchable = json.dumps(by_code[code], ensure_ascii=False)
        assert all(other not in searchable for other in other_codes)

    assert "对地短路或输出缺相" in " ".join(by_code["OC3"]["possible_causes"])
    assert "负载出现突变或异常" in " ".join(by_code["OC2"]["possible_causes"])
    assert "电网输入电压过低" in " ".join(by_code["OC1"]["possible_causes"])
    assert "电机过载" in by_code["OL1"]["title"]
    assert "变频器过载" in by_code["OL2"]["title"]


def test_drive_research_searches_and_displays_fault_stage():
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert "item.symptom, item.stage, item.finding" in html
    assert "故障阶段：" in html

def test_mm440_thermal_fault_codes_are_separate_diagnostic_paths():
    path = ROOT / "data" / "research" / "coal_prep_drive_research.json"
    research = json.loads(path.read_text(encoding="utf-8"))
    rows = [row for row in research["fault_cases"] if "MM440" in row["models"]]
    by_code = {row["code"]: row for row in rows}

    expected = {"F0004", "F0005", "F0011"}
    assert expected <= set(by_code)
    assert not any(row["code"] == "F0004 / F0005 / F0011" for row in rows)
    assert not any("/" in row["code"] for row in rows if row["code"] in expected)
    assert "风扇不工作" in " ".join(by_code["F0004"]["possible_causes"])
    assert "工作周期" in " ".join(by_code["F0005"]["possible_causes"])
    assert "电机过载" in " ".join(by_code["F0011"]["possible_causes"])
    assert "P1310" in " ".join(by_code["F0011"]["checks"])
    assert all(by_code[code]["grade"] == "A" for code in expected)
    assert all(by_code[code]["source"] == "https://support.industry.siemens.com/cs/attachments/11886916/MM440_OPI_engl_B1.pdf" for code in expected)

    searchable = {
        code: json.dumps(
            {key: by_code[code][key] for key in ("code", "title", "symptom", "possible_causes", "checks")},
            ensure_ascii=False,
        )
        for code in expected
    }
    for code, others in {
        "F0004": ("F0005", "F0011"),
        "F0005": ("F0004", "F0011"),
        "F0011": ("F0004", "F0005"),
    }.items():
        assert all(other not in searchable[code] for other in others)


def test_acs880_dc_link_messages_are_split_and_marked_as_warnings():
    path = ROOT / "data" / "research" / "coal_prep_drive_research.json"
    research = json.loads(path.read_text(encoding="utf-8"))
    rows = [row for row in research["fault_cases"] if "ACS880" in row["models"]]
    by_code = {row["code"]: row for row in rows}

    expected = {"A3A1", "A3A2", "A3AA"}
    assert expected <= set(by_code)
    assert not any("/" in row["code"] for row in rows if row["code"] in expected)
    assert all(by_code[code]["message_type"] == "warning" for code in expected)
    assert "驱动停止时" in by_code["A3A1"]["symptom"]
    assert "驱动停止时" in by_code["A3A2"]["symptom"]
    assert "尚未升至运行水平" in by_code["A3AA"]["symptom"]
    assert "95.01" in " ".join(by_code["A3A1"]["checks"])
    assert "预充电电阻" not in " ".join(by_code["A3AA"]["possible_causes"] + by_code["A3AA"]["checks"])
    assert all(by_code[code]["grade"] == "A" for code in expected)
    assert all(by_code[code]["source"] == "https://library.e.abb.com/public/b24019aa640f45bf83a14f04f53691fe/EN_ACS880_Primary_FW_manual_V_A4.pdf" for code in expected)
    for row in (by_code[code] for code in expected):
        assert "3AUA0000085967 Rev V" in row["note"]
        assert "Warning messages" in row["note"]


def test_drive_research_warning_type_is_searchable_and_visible():
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert "item.kind, item.message_type, item.brand" in html
    assert "厂家定义：警告消息（非故障跳闸）" in html

def test_fc360_fault_guidance_splits_dc_voltage_and_motor_phase_codes():
    path = ROOT / "data" / "research" / "coal_prep_drive_research.json"
    research = json.loads(path.read_text(encoding="utf-8"))
    rows = [row for row in research["fault_cases"] if "FC360" in row["models"]]
    by_code = {row["code"]: row for row in rows}

    expected = {"3", "7", "8", "30", "31", "32"}
    assert expected <= set(by_code)
    assert "7 / 8 DC overvoltage / undervoltage" not in by_code
    assert "3 / 30 / 31 / 32 No motor / motor phase loss" not in by_code
    assert by_code["3"]["message_type"] == "warning"
    assert by_code["7"]["message_type"] == "warning_alarm"
    assert by_code["8"]["message_type"] == "warning_alarm"
    assert all(by_code[code]["message_type"] == "alarm_trip_lock" for code in ("30", "31", "32"))
    assert "中间直流回路电压超过规定限值" in " ".join(by_code["7"]["possible_causes"])
    assert "低于电压警告低限" in " ".join(by_code["8"]["possible_causes"])
    assert "未连接电机" in by_code["3"]["symptom"]
    assert "U相缺失" in by_code["30"]["symptom"]
    assert "V相缺失" in by_code["31"]["symptom"]
    assert "W相缺失" in by_code["32"]["symptom"]
    assert all(by_code[code]["grade"] == "A" for code in expected)
    assert all(by_code[code]["source"] == "https://assets.danfoss.com/documents/latest/270583/AQ275643041267en-001301.pdf" for code in expected)
    for code in expected:
        assert "MG06A802" in by_code[code]["note"]
        assert "印刷页52" in by_code[code]["note"]


def test_fc360_warning_alarm_and_trip_lock_types_are_searchable_and_visible():
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert "item.message_type" in html
    assert "厂家定义：警告消息（非故障跳闸）" in html
    assert "厂家定义：警告/报警（无 Trip lock）" in html
    assert "厂家定义：报警并 Trip lock" in html

