from app.prompts import SAFETY_NOTE


def test_safety_note_does_not_apply_one_brand_voltage_threshold_to_all_equipment():
    assert "按该设备具体型号的手册" in SAFETY_NOTE
    assert "不要把其他品牌或系列" in SAFETY_NOTE
    assert "15 分钟" not in SAFETY_NOTE
    assert "42 V" not in SAFETY_NOTE


def test_diagnosis_prompt_includes_selected_machine_history():
    from app.routes_public import _build_prompt

    context = {
        "tag": "P-101",
        "series": "ATV320",
        "recent": [{"code": "OCF", "cause": "加速时过流", "remedy": "检查负载"}],
        "repeats": [{"code": "OCF", "n": 3}],
    }
    prompt = _build_prompt(["OCF"], [], [], "启动时跳故障", None, [], context)
    assert "<equipment_context>" in prompt
    assert "P-101" in prompt and "ATV320" in prompt
    assert '"n": 3' in prompt


def test_model_prompt_limits_unverified_numeric_and_terminal_claims():
    from app.prompts import SMALL_SYSTEM_PROMPT, SYSTEM_PROMPT

    assert "不得编造数值" in SMALL_SYSTEM_PROMPT
    assert "不得自行补充资料中没有的参数号、端子号" in SYSTEM_PROMPT


def test_local_conversation_fallback_asks_only_one_question():
    from app.routes_public import _conversation_fallback

    answer = _conversation_fallback(
        [{"series": "ATV320", "code": "OCF", "name": "输出过电流", "cause": "加速时电流过大", "remedy": "检查负载", "origin": "manual"}],
        [],
        [{
            "title": "过流排查",
            "causes": [{"c": "负载卡阻", "tell": "断电后检查机械负载"}],
            "steps": ["确认负载能否自由转动"],
            "ask": ["空载启动是否正常？", "故障是在加速阶段还是恒速阶段？"],
        }],
    )
    assert answer.count("下一步只确认一件事") == 1
    assert answer.count("？") == 1
    assert "故障是在加速阶段还是恒速阶段？" not in answer
    assert "不代表已确认根因" in answer
