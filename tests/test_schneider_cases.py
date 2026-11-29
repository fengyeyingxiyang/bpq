from pathlib import Path

from app.public_cases import load_public_cases


def test_bundled_schneider_cases_cover_requested_series():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = load_public_cases(path)
    schneider = [item for item in cases if item["brand"] == "施耐德"]
    series = {item["series"] for item in schneider}

    assert {"ATV600", "ATV900", "ATV71"}.issubset(series)
    assert len(schneider) >= 30
    assert all(item["source_url"].startswith("https://") for item in schneider)
    assert all(item["evidence_grade"] in {"A", "B", "C"} for item in schneider)


def test_schneider_cases_keep_model_and_evidence_distinctions():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = load_public_cases(path)
    schneider = [item for item in cases if item["brand"] == "施耐德"]

    assert any(item["series"] == "ATV71" and item["code"] == "SCF4" for item in schneider)
    assert any(item["series"] == "ATV600" and item["code"] == "InFr" for item in schneider)
    assert all(item.get("finding_status") for item in schneider)


def test_schneider_cases_exclude_unused_encoder_and_generator_applications():
    path = Path(__file__).resolve().parents[1] / "data" / "cases" / "public_inverter_cases.jsonl"
    cases = load_public_cases(path)
    schneider = [item for item in cases if item["brand"] == "施耐德"]

    assert not any(item["code"] == "MDCF" for item in schneider)
    assert not any(item["case_id"] == "schneider-atv71-generator-scf-01" for item in schneider)
    assert not any(item["case_id"] == "schneider-atv900-mdcf-cn-01" for item in schneider)
    assert not any("编码器" in str(item) or "encoder" in str(item).lower() for item in schneider)
