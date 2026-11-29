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
        "常见品牌变频器控制端子速查（按具体型号核对）",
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
    assert "siemens-mm430-f0003-03" not in ids
    assert all(item.get("site_priority") for item in cases)
    assert all(item.get("application_tags") for item in cases)
    repair = next(item for item in cases if item["case_id"] == "siemens-mm440-repair-f0022-11kw")
    assert "专业人员检修参考" in repair["notes"]
