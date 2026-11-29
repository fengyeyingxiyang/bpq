"""Load bundled, source-attributed public repair/diagnostic cases into the searchable document store."""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("public_cases")


def _case_text(case: dict) -> str:
    """Create a concise searchable case note without copying source passages."""
    fields = [
        ("案例编号", case.get("case_id", "")),
        ("现场适用度", case.get("site_priority", "")),
        ("适用设备标签", "、".join(case.get("application_tags", []))),
        ("证据等级", case.get("evidence_grade", "")),
        ("证据类型", case.get("finding_status", "")),
        ("故障现象", case.get("symptom", "")),
        ("发生阶段", case.get("stage", "")),
        ("检查过程", "；".join(case.get("checks", []))),
        ("分析结论", case.get("finding", "")),
        ("处理办法", case.get("repair", "")),
        ("验证结果", case.get("verification", "")),
        ("资料说明", case.get("notes", "")),
        ("来源标题", case.get("source_title", "")),
        ("来源日期", case.get("source_date", "")),
        ("来源链接", case.get("source_url", "")),
    ]
    return "\n".join(f"{name}：{value}" for name, value in fields if value)


def load_public_cases(path: str | Path) -> list[dict]:
    """Read JSONL records, rejecting malformed or untraceable entries."""
    cases = []
    seen = set()
    for line_no, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no}: invalid JSON: {exc}") from exc
        required = ("case_id", "brand", "series", "code", "title", "symptom",
                    "finding", "repair", "evidence_grade", "finding_status",
                    "source_title", "source_url")
        missing = [key for key in required if not str(item.get(key, "")).strip()]
        if missing:
            raise ValueError(f"{path}:{line_no}: missing fields: {', '.join(missing)}")
        if item["case_id"] in seen:
            raise ValueError(f"{path}:{line_no}: duplicate case_id {item['case_id']}")
        if item["evidence_grade"] not in {"A", "B", "C"}:
            raise ValueError(f"{path}:{line_no}: invalid evidence_grade")
        if not str(item["source_url"]).startswith(("https://", "http://")):
            raise ValueError(f"{path}:{line_no}: source_url must be http(s)")
        seen.add(item["case_id"])
        cases.append(item)
    return cases


def seed_public_cases(store, data_dir: str | Path, fallback_dir: str | Path | None = None) -> int:
    """Seed bundled cases once; existing local docs are never overwritten or deleted."""
    primary = Path(data_dir) / "cases" / "public_inverter_cases.jsonl"
    fallback = Path(fallback_dir) / "cases" / "public_inverter_cases.jsonl" if fallback_dir else None
    path = primary if primary.is_file() else fallback
    if not path or not path.is_file():
        return 0

    existing = {doc.get("title") for doc in store.list_docs()}
    added = 0
    for item in load_public_cases(path):
        title = f"[公开案例:{item['case_id']}] {item['title']}"[:100]
        if title in existing:
            continue
        store.create_doc(
            title=title,
            kind="case",
            series=item["series"],
            codes=[item["code"]],
            text=_case_text(item),
        )
        existing.add(title)
        added += 1
    if added:
        log.info("seeded %d source-attributed public inverter cases", added)
    return added
