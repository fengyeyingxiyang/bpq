import json
from pathlib import Path

import pytest

from app.public_cases import load_public_cases, seed_public_cases
from app.store import LocalStore


def _record(case_id="mm440-f0022-test"):
    return {
        "case_id": case_id,
        "brand": "西门子",
        "series": "MM440",
        "model": "MICROMASTER 440",
        "code": "F0022",
        "title": "运行间歇报F0022，检查I/O板连接",
        "symptom": "MM440运行一段时间后间歇报F0022，复位后可运行。",
        "stage": "运行中间歇",
        "checks": ["检查电机电缆绝缘", "检查I/O板和选件模块安装"],
        "finding": "案例资料指出可能为I/O板硬件连接接触不良。",
        "repair": "重新规范安装I/O板并复测。",
        "verification": "原始资料未提供长期运行数据。",
        "evidence_grade": "A",
        "finding_status": "manufacturer_case_guidance",
        "source_title": "西门子MM4 F0022案例集",
        "source_url": "https://support.industry.siemens.com/example.pdf",
        "source_date": "2015-11",
        "notes": "厂家案例指导，不等同于维修工单。",
    }



def test_case_search_index_includes_brand_series_model_and_fault_code(tmp_path):
    from app.public_cases import _case_text

    item = _record()
    item.update({
        "brand": "西门子",
        "series": "MM440",
        "model": "MICROMASTER 440 11kW",
        "code": "F0003",
    })
    searchable = _case_text(item)
    for expected in ("品牌：西门子", "系列：MM440", "具体型号：MICROMASTER 440 11kW", "故障代码：F0003"):
        assert expected in searchable


def test_load_public_cases_requires_source_and_unique_ids(tmp_path):
    path = tmp_path / "cases.jsonl"
    item = _record()
    path.write_text(json.dumps(item, ensure_ascii=False) + "\n", encoding="utf-8")
    loaded = load_public_cases(path)[0]
    assert loaded["case_id"] == item["case_id"]
    assert loaded["source_authority"] == "manufacturer_domain"
    assert loaded["source_authority_label"].startswith("厂家官方域名")

    item["source_url"] = ""
    path.write_text(json.dumps(item, ensure_ascii=False) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing fields"):
        load_public_cases(path)


def test_load_public_cases_rejects_high_grade_third_party_source(tmp_path):
    path = tmp_path / "cases.jsonl"
    item = _record()
    item["source_url"] = "https://device.report/manual.pdf"
    item["evidence_grade"] = "A"
    path.write_text(json.dumps(item, ensure_ascii=False) + chr(10), encoding="utf-8")
    with pytest.raises(ValueError, match="must use evidence_grade C"):
        load_public_cases(path)


def test_source_host_classification_does_not_trust_third_party_mirrors(tmp_path):
    from app.public_cases import _source_authority

    assert _source_authority("https://support.industry.siemens.com/manual.pdf")[1] == "manufacturer_domain"
    assert _source_authority("https://www.ad.siemens.com.cn/thread/1")[1] == "community"
    host, authority, label = _source_authority("https://device.report/manual.pdf")
    assert host == "device.report"
    assert authority == "third_party_host"
    assert "第三方" in label
    with pytest.raises(ValueError, match="https"):
        _source_authority("http://support.industry.siemens.com/manual.pdf")
    with pytest.raises(ValueError, match="credentials"):
        _source_authority("https://user:pass@support.industry.siemens.com/manual.pdf")


def test_seed_public_cases_is_idempotent_and_searchable(tmp_path):
    data_dir = tmp_path / "data"
    cases_dir = data_dir / "cases"
    cases_dir.mkdir(parents=True)
    path = cases_dir / "public_inverter_cases.jsonl"
    path.write_text(json.dumps(_record(), ensure_ascii=False) + "\n", encoding="utf-8")

    store = LocalStore(tmp_path / "local")
    assert seed_public_cases(store, data_dir) == 1
    assert seed_public_cases(store, data_dir) == 0

    results = store.search(["F0022"], "MM440 I/O板 接触不良 运行间歇", "MM440", limit=5)
    assert results
    assert any("mm440-f0022-test" in result.get("snippet", "") for result in results)
    assert any("厂家官方域名" in result.get("snippet", "") for result in results)



def test_seed_enriches_legacy_public_case_without_overwriting_user_edits(tmp_path):
    data_dir = tmp_path / "data"
    cases_dir = data_dir / "cases"
    cases_dir.mkdir(parents=True)
    path = cases_dir / "public_inverter_cases.jsonl"
    item = _record()
    path.write_text(json.dumps(item, ensure_ascii=False) + "\n", encoding="utf-8")

    store = LocalStore(tmp_path / "local")
    title = f"[公开案例:{item['case_id']}] {item['title']}"[:100]
    old_text = f"来源链接：{item['source_url']}\n管理员补充：保留这条修改"
    store.create_doc(title=title, kind="case", series=item["series"], codes=[item["code"]], text=old_text)
    assert seed_public_cases(store, data_dir) == 0
    docs = store.list_docs()
    enriched = store.get_doc(next(x["id"] for x in docs if x["title"] == title))
    assert "管理员补充：保留这条修改" in enriched["text"]
    assert "来源网站性质：厂家官方域名" in enriched["text"]


def test_case_index_includes_field_relevance_and_equipment_tags(tmp_path):
    item = _record()
    item["site_priority"] = "核心常见故障"
    item["application_tags"] = ["水泵", "渣浆泵", "运输皮带"]
    data_dir = tmp_path / "data"
    cases_dir = data_dir / "cases"
    cases_dir.mkdir(parents=True)
    path = cases_dir / "public_inverter_cases.jsonl"
    path.write_text(json.dumps(item, ensure_ascii=False) + "\n", encoding="utf-8")

    store = LocalStore(tmp_path / "local")
    assert seed_public_cases(store, data_dir) == 1
    results = store.search(["F0022"], "核心常见故障 渣浆泵 运输皮带", "MM440", limit=5)
    assert results
    assert any("核心常见故障" in result.get("snippet", "") for result in results)
    assert any("渣浆泵" in result.get("snippet", "") for result in results)




def test_priority_drive_series_cases_keep_brand_model_and_code_scope():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = load_public_cases(path)
    target_series = {"ACS880", "PowerFlex 755", "MD520", "MM440", "SINAMICS GH180 6SR5"}
    selected = [case for case in cases if case["series"] in target_series]
    assert {case["series"] for case in selected} == target_series
    from app.public_cases import _case_text

    for case in selected:
        searchable = _case_text(case)
        assert f"品牌：{case['brand']}" in searchable
        assert f"系列：{case['series']}" in searchable
        assert f"具体型号：{case['model']}" in searchable
        assert f"故障代码：{case['code']}" in searchable


def test_bundled_case_evidence_grades_follow_declared_source_levels():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = load_public_cases(path)
    faq_statuses = {
        "manufacturer_faq_diagnostic",
        "manufacturer_faq_guidance",
        "manufacturer_service_diagnostic",
        "manufacturer_firmware_bulletin",
        "manufacturer_communication_reference",
        "manufacturer_safety_diagnostic",
        "manufacturer_application_note",
        "manufacturer_diagnostic_reference",
    }
    for case in cases:
        if case["source_authority"] in {"third_party_host", "community"}:
            assert case["evidence_grade"] == "C", case["case_id"]
        elif case["finding_status"] in faq_statuses:
            assert case["evidence_grade"] == "B", case["case_id"]


def test_public_cases_keep_alarm_codes_aligned_with_original_sources():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}

    # The repair-shop article documents F0001 during bench diagnosis; it does
    # not report F0022 as the original field alarm.
    repair = cases["siemens-mm440-repair-f0001-11kw"]
    assert repair["code"] == "F0001"
    assert "F0022" not in repair["code"]

    # Danfoss Alarm 14 is supported by an official FC 301/FC 302 guide.
    danfoss = cases["danfoss-fc302-alarm14-manual"]
    assert danfoss["evidence_grade"] == "A"
    assert danfoss["source_authority"] == "manufacturer_domain"
    assert "assets.danfoss.com" in danfoss["source_url"]

    # ABB documents A2B3 as a warning; parameter 31.20 can make it trip as 2330.
    abb = cases["acs880-a2b3-abb-fw-manual-2026"]
    assert abb["code"] == "A2B3 / 2330"
    assert "31.20" in abb["notes"]


def test_invt_gd200a_eth1_and_eth2_are_separate_source_defined_cases():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}
    eth1 = cases["invt-gd200a-earth-fault-manual"]
    eth2 = cases["invt-gd200a-eth2-ground-fault-manual"]

    assert eth1["code"] == "ETH1"
    assert "电流检测回路" in eth1["finding"]
    eth1_search_fields = " ".join([eth1["title"], eth1["symptom"], *eth1["checks"], eth1["finding"], eth1["repair"], eth1["notes"]])
    assert "ETH2" not in eth1_search_fields
    assert eth2["code"] == "ETH2"
    assert "功率设定" in eth2["finding"]
    assert eth1["source_url"] == eth2["source_url"]
    assert eth1["evidence_grade"] == eth2["evidence_grade"] == "A"


def test_siemens_mm4_support_faqs_are_grade_b_not_manual_grade_a():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}
    faq_ids = {
        "siemens-mm440-f0022-01", "siemens-mm440-f0022-02",
        "siemens-mm440-f0022-03", "siemens-mm440-f0022-04",
        "siemens-mm440-f0022-05", "siemens-mm440-f0022-06",
        "siemens-mm440-f0003-01", "siemens-mm440-f0003-02",
        "siemens-mm440-f0001-03", "siemens-mm440-f0001-04",
        "siemens-mm440-f0001-05", "mm440-f0003-manufacturer-guidance-2026",
    }
    assert all(cases[case_id]["evidence_grade"] == "B" for case_id in faq_ids)
    assert all(cases[case_id]["finding_status"] == "manufacturer_faq_guidance" for case_id in faq_ids)

    # The separately sourced MM440 parameter manual remains a grade-A document.
    assert cases["siemens-mm440-f0002-01"]["evidence_grade"] == "A"


def test_distinct_public_fault_codes_are_not_merged_in_searchable_case_text():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}

    pairs = [
        ("schneider-atv600-opf-01", "OPF1", "OPF2"),
        ("schneider-atv600-opf2-three-phase-output-loss", "OPF2", "OPF1"),
        ("schneider-atv900-opf-01", "OPF1", "OPF2"),
        ("schneider-atv900-opf2-three-phase-output-loss", "OPF2", "OPF1"),
        ("pf755-fault-12-hardware-overcurrent-manual-2026", "12", "13"),
        ("pf755-fault-13-ground-fault-manual-2026", "13", "12"),
        ("md290-err06-deceleration-overvoltage-guide", "Err06", "Err07"),
        ("md290-err07-constant-speed-overvoltage-guide", "Err07", "Err06"),
    ]
    for case_id, expected_code, forbidden_code in pairs:
        case = cases[case_id]
        assert case["code"] == expected_code
        searchable = " ".join([
            case["title"], case["symptom"], case["stage"],
            *case["checks"], case["finding"], case["repair"],
            case["verification"], case["notes"],
        ])
        assert forbidden_code not in searchable

    assert cases["pf755-fault-12-hardware-overcurrent-manual-2026"]["evidence_grade"] == "A"
    assert cases["pf755-fault-13-ground-fault-manual-2026"]["evidence_grade"] == "A"
    assert cases["md290-err06-deceleration-overvoltage-guide"]["evidence_grade"] == "C"
    assert cases["md290-err07-constant-speed-overvoltage-guide"]["evidence_grade"] == "C"


def test_atv_cnf_modbus_timeout_is_not_applied_to_other_fieldbuses():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}
    for case_id in ("schneider-atv600-cnf-01", "schneider-atv900-cnf-01"):
        case = cases[case_id]
        searchable = " ".join([case["title"], case["symptom"], *case["checks"], case["finding"], case["repair"], case["notes"]])
        assert "tto" in searchable
        assert "仅" in searchable
        assert "其他协议" in searchable or "非Modbus" in searchable
        assert "不能" in searchable


def test_atv_cnf_cases_distinguish_embedded_interfaces_from_option_cards():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}
    for case_id in ("schneider-atv600-cnf-01", "schneider-atv900-cnf-01"):
        case = cases[case_id]
        searchable = " ".join([case["title"], case["symptom"], *case["checks"], case["finding"], case["repair"], case["notes"]])
        assert "嵌入式" in searchable
        assert "选件卡" in searchable
        assert "tto" in searchable
        assert "不能" in searchable


def test_inovance_md520_cases_use_official_commissioning_guide():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}
    for case_id, code in (
        ("md520-e0021-service-faq-2026", "E002.1"),
        ("md520-e0051-bus-overvoltage-reference", "E005.1"),
    ):
        case = cases[case_id]
        assert case["code"] == code
        assert case["evidence_grade"] == "A"
        assert case["finding_status"] == "manufacturer_manual_guidance"
        assert case["source_authority"] == "manufacturer_domain"
        assert "inovance.eu/fileadmin/downloads/Manuals/EN/MD520/" in case["source_url"]
        assert "19011715" in case["source_url"]

    from app.public_cases import _source_authority
    assert _source_authority("https://www.inovance.com/support/manual.pdf")[1] == "manufacturer_domain"
    assert _source_authority("https://www.inovance.eu/manual.pdf")[1] == "manufacturer_domain"


def test_abb_acs580_2330_manual_case_declares_firmware_scope():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}
    case = cases["abb-acs580-2330-manual"]

    assert case["code"] == "2330"
    assert case["evidence_grade"] == "A"
    assert case["finding_status"] == "manual_diagnostic"
    assert "3AXD50000016097 Rev G" in case["notes"]
    assert "ASCKX version 2.14" in case["notes"]
    assert "ASCK2" in case["notes"] and "ASCK4" in case["notes"]
    assert "核对现场固件版本" in case["notes"]



def test_cross_brand_fault_code_collisions_keep_original_device_identity():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = {case["case_id"]: case for case in load_public_cases(path)}

    # Numeric event identifiers are not globally unique: keep the manufacturer,
    # product family and source-defined wording attached to each code.
    pf12 = cases["pf755-fault-12-hardware-overcurrent-manual-2026"]
    pf13 = cases["pf755-fault-13-ground-fault-manual-2026"]
    assert (pf12["brand"], pf12["series"], pf12["code"]) == ("AB", "PowerFlex 755", "12")
    assert (pf13["brand"], pf13["series"], pf13["code"]) == ("AB", "PowerFlex 755", "13")
    assert "HW OverCurrent" in pf12["symptom"]
    assert "Ground Fault" in pf13["symptom"]

    md_overcurrent = cases["md520-e0021-service-faq-2026"]
    md_overvoltage = cases["md520-e0051-bus-overvoltage-reference"]
    assert (md_overcurrent["brand"], md_overcurrent["series"], md_overcurrent["code"]) == ("汇川", "MD520", "E002.1")
    assert (md_overvoltage["brand"], md_overvoltage["series"], md_overvoltage["code"]) == ("汇川", "MD520", "E005.1")

    abb = cases["acs880-a2b3-abb-fw-manual-2026"]
    assert (abb["brand"], abb["series"], abb["code"]) == ("ABB", "ACS880", "A2B3 / 2330")
    assert "31.20" in abb["notes"] and "预警" in abb["notes"] and "跳闸故障代码为2330" in abb["notes"]

    # GH180's issue is a symptom phrase, not a numeric alarm code. It must not
    # be normalized into an unrelated numeric code by generic code matching.
    gh180 = cases["gh180-belt-dual-drive-loadshare-community-2026"]
    assert gh180["series"] == "SINAMICS GH180 6SR5"
    assert gh180["code"] == "启动电流分配不均"
    assert gh180["evidence_grade"] == "C"
    assert "不能直接判定根因" in gh180["finding"]
