"""Load bundled, source-attributed public repair/diagnostic cases into the searchable document store."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("public_cases")

# Hostnames are checked by DNS suffix boundary, never by substring. This labels
# the hosting domain, not the truth of the document's contents.
_MANUFACTURER_HOST_SUFFIXES = (
    "se.com", "schneider-electric.cn", "industry.siemens.com",
    "invt.com", "inovance.com", "inovance.eu", "abb.com", "rockwellautomation.com", "danfoss.com",
)
_COMMUNITY_HOST_SUFFIXES = ("ad.siemens.com.cn",)


def _source_authority(source_url: str) -> tuple[str, str, str]:
    """Return a conservative source-host classification and display label."""
    parsed = urlsplit(str(source_url).strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme.lower() != "https" or not host or parsed.username or parsed.password:
        raise ValueError("source_url must be a valid https URL without embedded credentials")
    if parsed.port is not None:
        raise ValueError("source_url must not specify a non-standard port")
    if any(host == suffix or host.endswith("." + suffix) for suffix in _COMMUNITY_HOST_SUFFIXES):
        return host, "community", "社区资料（非厂家正式手册/公告）"
    if any(host == suffix or host.endswith("." + suffix) for suffix in _MANUFACTURER_HOST_SUFFIXES):
        return host, "manufacturer_domain", "厂家官方域名（仍需核对文档型号及版本）"
    return host, "third_party_host", "第三方网站托管/转载（非官方来源域名）"


def _case_text(case: dict) -> str:
    """Create a concise searchable case note without copying source passages."""
    fields = [
        ("案例编号", case.get("case_id", "")),
        ("品牌", case.get("brand", "")),
        ("系列", case.get("series", "")),
        ("具体型号", case.get("model", "")),
        ("故障代码", case.get("code", "")),
        ("现场适用度", case.get("site_priority", "")),
        ("适用设备标签", "、".join(case.get("application_tags", []))),
        ("证据等级", case.get("evidence_grade", "")),
        ("证据类型", case.get("finding_status", "")),
        ("来源网站性质", case.get("source_authority_label", "")),
        ("来源域名", case.get("source_host", "")),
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
        try:
            host, authority, authority_label = _source_authority(item["source_url"])
        except ValueError as exc:
            raise ValueError(f"{path}:{line_no}: {exc}") from exc
        # Third-party mirrors and community posts can be useful leads, but
        # their hosting domain cannot support A/B evidence grading. Keep them
        # at grade C until the claim is independently verified from an official
        # manufacturer source.
        if authority != "manufacturer_domain" and item["evidence_grade"] != "C":
            raise ValueError(
                f"{path}:{line_no}: community/third-party sources must use evidence_grade C"
            )
        item["source_host"] = host
        item["source_authority"] = authority
        item["source_authority_label"] = authority_label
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

    existing = {doc.get("title"): doc for doc in store.list_docs()}
    added = 0
    for item in load_public_cases(path):
        title = f"[公开案例:{item['case_id']}] {item['title']}"[:100]
        if title in existing:
            # Safely enrich an older bundled record in place, but only when its
            # original source URL still matches; never overwrite an edited note.
            current = store.get_doc(existing[title]["id"])
            marker = "来源网站性质："
            source_marker = f"来源链接：{item['source_url']}"
            if marker not in current.get("text", "") and source_marker in current.get("text", ""):
                enriched = current["text"] + f"\n{marker}{item['source_authority_label']}\n来源域名：{item['source_host']}"
                store.update_doc(
                    doc_id=current["id"], title=current["title"], kind=current["kind"],
                    series=current["series"], codes=current["codes"], text=enriched,
                )
            continue
        store.create_doc(
            title=title,
            kind="case",
            series=item["series"],
            codes=[item["code"]],
            text=_case_text(item),
        )
        added += 1
    if added:
        log.info("seeded %d source-attributed public inverter cases", added)
    return added
