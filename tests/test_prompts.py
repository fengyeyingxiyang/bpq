from app.prompts import SAFETY_NOTE


def test_safety_note_does_not_apply_one_brand_voltage_threshold_to_all_equipment():
    assert "按该设备具体型号的手册" in SAFETY_NOTE
    assert "不要把其他品牌或系列" in SAFETY_NOTE
    assert "15 分钟" not in SAFETY_NOTE
    assert "42 V" not in SAFETY_NOTE
