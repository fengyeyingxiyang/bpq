"""Public API of the query page: health, site, series, diagnose, retrofit plans, symptom flows."""
from __future__ import annotations

import asyncio
import io
import json
import re
from urllib.parse import urlsplit, urlunsplit

from fastapi import File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from . import ocr
from .prompts import CONVERSATION_INSTRUCTIONS, IMAGE_PROMPT, PLAN_SMALL_SYSTEM_PROMPT, PLAN_SYSTEM_PROMPT, SAFETY_NOTE, SMALL_SYSTEM_PROMPT, SYSTEM_PROMPT, plain_answer
from . import routes_equipment
from .llm import LLMError, parse_json_object
from . import version

from .deps import accounts, diagnoses, equip, events, expert, flows, kb, llm, log, notifier, plans, settings, store, usage
from .core import _check_rate, _site, public
from .config import data_file
from .public_cases import load_public_cases
from .kb import norm


_PARAM_RE = re.compile(r"\[([^\]\[]{2,40})\]\s*([A-Za-z][A-Za-z0-9]{1,6})?")


_BARE_PARAM_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,5}[0-9]?-?)(?![A-Za-z0-9])")


_NOT_PARAMS = {
    "PLC", "EMC", "IGBT", "PTC", "CPU", "LED", "USB", "CAN", "PWM", "STO", "DC", "AC", "VDC", "RMS", "EEPROM", "RTC",
    "ATV", "IP", "IO", "DI", "AI", "AO", "DO", "PT", "NTC", "PID", "FDR", "MDL", "AFE", "BU", "LH", "PCBA", "CPLD",
    "TCP", "HMI", "LCD", "PC", "RS", "CRC", "SD", "VW", "NO", "NC", "IEC", "UL", "EN", "AWG", "GG",
}


def _explicit_code_tokens(raw: str) -> list[str]:
    """Keep well-formed codes from the dedicated code field even when the KB has no entry yet."""
    out: list[str] = []
    for token in re.split(r"[,，;；、/／\s:：#]+", raw or ""):
        token = token.strip()
        if not token:
            continue
        numeric = token.isdigit() and 2 <= len(token) <= 5
        alpha = token.isalpha() and 2 <= len(token) <= 10 and (token.isupper() or (token.islower() and len(token) <= 5))
        mixed = any(ch.isdigit() for ch in token) and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9.\-]{1,15}", token))
        normalized = token.upper() if alpha else token
        if (numeric or alpha or mixed) and normalized not in out:
            out.append(normalized)
    return out[:8]


_DOTTED_NUMERIC_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]{0,5}\.\d{1,3}(?![A-Za-z0-9])"
)
_LABELLED_DOTTED_CODE_RE = re.compile(
    r"(?:故障(?:代码|码)?|报警(?:代码|码)?|报|显示|fault(?:\s+code)?|alarm(?:\s+code)?|error(?:\s+code)?|code)"
    r"\s*[:：#]?\s*"
    r"([A-Za-z][A-Za-z0-9]{0,5}\.\d{1,3})(?![A-Za-z0-9])",
    re.I,
)


def _code_identity(token: str) -> str:
    value = re.sub(r"[\s_-]", "", str(token or "")).lower()
    if re.fullmatch(r"[a-z][a-z0-9]{0,5}\.\d{1,3}", value):
        return value
    return value.replace(".", "")


def _append_unique_codes(target: list[str], values: list[str]) -> None:
    seen = {_code_identity(item) for item in target}
    for value in values:
        token = str(value or "").strip()
        key = _code_identity(token)
        if token and key and key not in seen:
            target.append(token)
            seen.add(key)


def _dotted_numeric_code_tokens(raw: str) -> list[str]:
    """Extract explicit dotted numeric subcodes from a panel/OCR result."""
    return list(dict.fromkeys(match.group(0).upper() for match in _DOTTED_NUMERIC_CODE_RE.finditer(raw or "")))


def _labelled_dotted_code_tokens(raw: str) -> list[str]:
    """Extract dotted subcodes from free text only when a fault/alarm label introduces them."""
    return list(dict.fromkeys(match.group(1).upper() for match in _LABELLED_DOTTED_CODE_RE.finditer(raw or "")))


def _fault_params(entries: list[dict]) -> list[str]:
    """Parameter names/codes mentioned in the fault entries, e.g. '[进线接触器动作超时] LCT' -> both parts.

    The manual explains these parameters on other pages, so searching for them finds the pages
    the remedy tells the electrician to go and check.
    """
    out: list[str] = []
    for e in entries[:6]:
        text = f"{e.get('cause', '')} {e.get('remedy', '')}"
        for m in _PARAM_RE.finditer(text):
            for g in m.groups():
                if g and g not in out:
                    out.append(g)
        # parameter codes written without brackets (CLI, HRFC, tUn ...): mixed/upper-case short tokens
        for m in _BARE_PARAM_RE.finditer(text):
            tok = m.group(1)
            if (tok.upper().rstrip("-") in _NOT_PARAMS) or tok.islower() or tok in out:
                continue
            out.append(tok)
    return out[:12]


def _entry_source_rank(origin: str) -> int:
    return {"manual": 0, "case": 1, "local": 2, "auto": 3}.get(origin, 4)


_SERIES_SCOPE_SPLIT_RE = re.compile(r"[/／,，、;；|+&]+")


def _document_series_ids(raw: str) -> set[str]:
    """Canonical series IDs represented by a document's single- or multi-series tag."""
    resolver = getattr(kb, "resolve_series", None)
    out: set[str] = set()
    for part in _SERIES_SCOPE_SPLIT_RE.split(str(raw or "")):
        value = part.strip()
        if not value:
            continue
        canonical = resolver(value) if callable(resolver) else None
        out.add(norm(canonical or value))
    return out


def _site_search(codes: list[str], entries: list[dict], text: str, series_id: str | None, limit: int, params: list[str] | None = None) -> list[dict]:
    # Carry brand/model context into the document query. The selected series is
    # a hard filter; when no model is selected, only a single unambiguous series
    # from the exact-code entries may be added as query context.
    series_info = {norm(item.get("id", "")): item for item in kb.series_list()}
    selected_info = series_info.get(norm(series_id or ""), {})
    names = " ".join(e.get("name", "") for e in entries[:3])
    candidate_series = {norm(e.get("series", "")) for e in entries if e.get("series")}
    candidate_brands = {norm(e.get("brand", "")) for e in entries if e.get("brand")}
    scope_terms = []
    if series_id:
        scope_terms.extend([series_id, selected_info.get("title", ""), selected_info.get("brand", "")])
    elif len(candidate_series) == 1:
        only_series = next(iter(candidate_series))
        info = series_info.get(only_series, {})
        scope_terms.extend([info.get("id", ""), info.get("title", ""), info.get("brand", "")])
    query_text = " ".join([text, names, *scope_terms]).strip()
    search_kwargs = {
        "params": _fault_params(entries) if params is None else params,
        "snippet_size": 550 if settings.small_model else 800,
    }
    # Let the document index canonicalize individual members of compound tags
    # such as "ATV630/ATV930" without weakening the selected-model boundary.
    resolver = getattr(kb, "resolve_series", None)
    if callable(resolver):
        search_kwargs["series_resolver"] = resolver
    results = store.search(
        codes, query_text, series_id, max(limit * 3, limit), **search_kwargs,
    )
    source_rank = {"manual": 0, "case": 1, "wiring": 2, "drawing": 2, "note": 3}
    trust_labels = {
        "manual": "手册资料（核对厂家及版本）",
        "case": "案例资料（核对来源及适用条件）",
        "wiring": "现场接线资料",
        "drawing": "现场图纸资料",
        "note": "普通现场笔记",
    }
    scoped_results = []
    for item in results:
        item_series_ids = _document_series_ids(item.get("series", ""))
        # Defend the model boundary here as well as in LocalStore. A document
        # tagged for ATV600/ATV900 applies to either series, but not to ATV610.
        if series_id and norm(series_id) not in item_series_ids:
            continue
        matching_ids = item_series_ids & candidate_series
        info = selected_info if series_id and norm(series_id) in item_series_ids else (
            series_info.get(sorted(matching_ids)[0], {}) if matching_ids
            else series_info.get(sorted(item_series_ids)[0], {}) if item_series_ids
            else {}
        )
        brands = sorted({
            series_info[sid].get("brand", "").strip()
            for sid in item_series_ids
            if sid in series_info and series_info[sid].get("brand", "").strip()
        })
        brand = selected_info.get("brand", "") if series_id and norm(series_id) in item_series_ids else "、".join(brands)
        series_match = bool(matching_ids) or bool(series_id and norm(series_id) in item_series_ids)
        brand_match = bool({norm(value) for value in brands} & candidate_brands)
        item["brand"] = brand
        item["model_scope"] = "已标注系列" if item.get("series") else "未标注型号（通用资料）"
        item["trust_label"] = trust_labels.get(item.get("kind"), "未分类资料")
        item["applicability_label"] = (
            "与所选系列一致" if series_id
            else "与故障代码候选系列一致，仍需核对铭牌" if series_match
            else "已标注系列，使用前核对设备型号" if item.get("series")
            else "通用资料，不能据此确定型号参数"
        )
        # Keep the document's retrieval score as the primary signal. Brand/model
        # applicability is a tie-breaker only: a weak page from the matching
        # series must not outrank a much stronger exact-code/symptom match.
        item["_applicability_rank"] = 0 if series_match else (1 if brand_match else 2)
        item["_source_rank"] = source_rank.get(item.get("kind"), 4)
        scoped_results.append(item)
    # Evidence relevance first, then device applicability, then source authority.
    scoped_results.sort(key=lambda item: (
        -float(item.get("score", 0)),
        item["_applicability_rank"],
        item["_source_rank"],
    ))
    for item in scoped_results:
        item.pop("_applicability_rank", None)
        item.pop("_source_rank", None)
    return scoped_results[:limit]


def _rank_code_entries(entries: list, note: str, series_id: str | None) -> list:
    """Rank duplicate exact-code entries by symptom fit, then source and model identity."""
    # Use object identity for the symptom ranking map. Entry IDs are not
    # guaranteed to be globally unique across imported/local records; keying by
    # (series, code, id) can silently overwrite a better match.
    symptom_order = {}
    if note.strip():
        matches = kb.search_text(note, series_id, limit=max(20, len(kb.entries)))
        symptom_order = {id(entry): rank for rank, entry in enumerate(matches)}
    return sorted(
        entries,
        key=lambda entry: (
            # A close symptom match must beat a generic manual entry for the
            # same code. Source authority remains the tie-breaker when symptom
            # relevance is equal or unavailable.
            symptom_order.get(id(entry), 10_000),
            _entry_source_rank(entry.origin),
            -entry.hits if entry.origin == "case" else 0,
            norm(entry.brand),
            norm(entry.series),
        ),
    )


def _ambiguous_code_candidates(entries: list, series_id: str | None) -> list[dict]:
    """Expose cross-series exact-code ambiguity instead of silently implying one model."""
    if series_id:
        return []
    grouped: dict[str, dict] = {}
    for entry in entries:
        code = str(getattr(entry, "code", "") or "").strip()
        series = str(getattr(entry, "series", "") or "").strip()
        if not code or not series:
            continue
        key = norm(code)
        group = grouped.setdefault(key, {"code": code, "candidates": {}})
        brand = str(getattr(entry, "brand", "") or "").strip()
        candidate_key = (norm(brand), norm(series))
        group["candidates"].setdefault(candidate_key, {
            "brand": brand,
            "series": series,
        })
    ambiguous = []
    for group in grouped.values():
        candidates = group["candidates"]
        if len(candidates) < 2:
            continue
        values = sorted(
            candidates.values(),
            key=lambda item: (norm(item["brand"]), norm(item["series"])),
        )
        ambiguous.append({"code": group["code"], "candidates": values})
    return sorted(ambiguous, key=lambda item: norm(item["code"]))


def _prepare_image(data: bytes) -> tuple[bytes, str]:
    """Validate and downscale an uploaded image; returns (bytes, mime)."""
    try:
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        img.thumbnail((1600, 1600))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=85)
        return out.getvalue(), "image/jpeg"
    except Exception as exc:  # not an image, or unsupported format
        raise HTTPException(400, "无法识别这张图片，请换一张 JPG/PNG 照片") from exc


def _build_prompt(codes: list[str], entries: list[dict], notes: list[dict], note: str, image_reading: dict | None, fams: list[dict] | None = None, equipment_context: dict | None = None, conversation_history: list[dict] | None = None, ambiguous_codes: list[dict] | None = None) -> str:
    ref = json.dumps(
        [
            {k: e[k] for k in ("brand", "series", "code", "name", "cause", "remedy", "reset_label", "origin")}
            for e in entries
        ],
        ensure_ascii=False,
        indent=1,
    )
    parts = [
        f"用户查询的故障代码：{', '.join(codes) if codes else '（未识别到）'}",
        f"<reference>\n{ref}\n</reference>",
    ]
    if ambiguous_codes:
        parts.append(
            "注意：以下故障代码在多个品牌/系列中均有记录，用户尚未明确选择设备型号。"
            "必须把它们作为不同设备的候选解释，不能混用参数、接线或维修步骤；"
            "先要求核对设备铭牌品牌和完整型号。\n"
            + json.dumps(ambiguous_codes, ensure_ascii=False, indent=1)
        )
    if equipment_context:
        parts.append(f"<equipment_context>\n{json.dumps(equipment_context, ensure_ascii=False, indent=1)}\n</equipment_context>")
    if conversation_history:
        safe_history = [
            {"role": str(m.get("role", ""))[:12], "content": str(m.get("content", ""))[:1800]}
            for m in conversation_history[-12:]
            if isinstance(m, dict) and m.get("role") in ("user", "assistant")
        ]
        if safe_history:
            parts.append(f"<conversation_history>\n{json.dumps(safe_history, ensure_ascii=False, indent=1)}\n</conversation_history>")
    if notes:
        site = json.dumps(
            [{"title": n["title"], "type": n["kind_label"], "brand": n.get("brand", ""), "series": n["series"], "model_scope": n.get("model_scope", ""), "page": n["page"], "content": n["snippet"]} for n in notes],
            ensure_ascii=False,
            indent=1,
        )
        parts.append(f"<site_notes>\n{site}\n</site_notes>")
    if fams:
        parts.append(f"<expert>\n{expert.for_prompt(fams, compact=settings.small_model)}\n</expert>")
    if note:
        parts.append(f"<user_note>\n{note}\n</user_note>")
    if image_reading:
        parts.append(f"<image_reading>\n{json.dumps(image_reading, ensure_ascii=False)}\n</image_reading>")
    parts.append("请按规则给出诊断说明。")
    return "\n\n".join(parts)


@public.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "llm": llm.provider if llm.enabled else "none",
        "model": llm.model if llm.enabled else "",
        "series": len(kb.series),
        "entries": len(kb.entries),
        "admin": bool(settings.tokens or accounts.count()),
        "cases": settings.cases_enabled,
        "admin_hint": None if settings.tokens else settings.admin_hint(),
        "profile": "small" if settings.small_model else "full",
        "families": len(expert.families),
        "plans": len(plans.plans),
        "version": version.info()["version"],
        "version_label": version.label(),
        "build": version.info()["build"],
        "commit": version.info()["commit"],
        "date": version.info()["date"],
    }


@public.get("/api/site")
def site() -> dict:
    return _site()


@public.get("/api/series")
def series() -> JSONResponse:
    return JSONResponse(kb.series_list(), headers={"Cache-Control": "no-store"})


_ROCKWELL_CHINESE_LIBRARY = "https://www.rockwellautomation.com.cn/support/documentation/literature-library.html"
_SIEMENS_CHINESE_SUPPORT = "https://support.industry.siemens.com/cs/cn/zh/"
_ABB_CHINESE_DRIVES = "https://new.abb.com/drives/zh?country=CN"
_DANFOSS_CHINESE_DOWNLOADS = "https://www.danfoss.com/zh-cn/service-and-support/downloads/"
_SCHNEIDER_CHINESE_DOWNLOADS = "https://www.se.com/cn/zh/download/"


def _chinese_source_link(url: str, context: str = "") -> tuple[str, str, str]:
    """Return a Chinese manufacturer page/document, never a guessed translation."""
    raw = str(url or "").strip()
    if not raw:
        return raw, "", ""

    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    path = parts.path
    details = f"{context} {raw}".lower()
    target = raw
    note = ""

    # Schneider references sometimes have different document numbers by language.
    # Map only language pairs confirmed by the manufacturer's document tables.
    if host.endswith("se.com"):
        doc_match = re.search(r"/(?:download/document|doc)/([^/]+)/?", path, re.IGNORECASE)
        doc_ref = doc_match.group(1).upper() if doc_match else ""
        schneider_cn_refs = {
            "EAV64381": "EAV64386",  # ATV610 installation manual
            "EAV64387": "EAV64393",  # ATV610 programming manual
            "EAV64301": "EAV64317",  # ATV630/650 installation manual
            "EAV64318": "EAV64324",  # ATV600 programming manual
            "NHA80757": "NHA80762",  # ATV900 programming manual
            "NHA80932": "NHA80937",  # ATV930/950 installation manual
        }
        if (
            "/tw/zh/" in path.lower()
            or "/cn/zh/" in path.lower()
            or re.search(r"(?:^|[_-])cn(?:[_\-.]|$)", path.lower())
            or "中文" in context
        ):
            # Already a Chinese document/page in the catalog; do not demote it to a search page.
            pass
        elif doc_ref in schneider_cn_refs:
            cn_ref = schneider_cn_refs[doc_ref]
            target = f"https://www.se.com/cn/zh/download/document/{cn_ref}/"
            note = f"已换成厂家目录确认的中文版文档编号 {cn_ref}；与英文原件编号不同，请核对手册修订版。"
        elif doc_match:
            target = _SCHNEIDER_CHINESE_DOWNLOADS
            note = f"未确认出版号 {doc_ref} 有对应的中文版原件，已转到施耐德中文资料下载中心；可按型号或出版号 {doc_ref} 检索。"
        elif re.search(r"/(?:us|my|in|ph|za|eg|hk)/(?:en|zh)(?=/)", path, re.IGNORECASE):
            localized_path = re.sub(
                r"/(?:us|my|in|ph|za|eg|hk)/(?:en|zh)(?=/)",
                "/cn/zh",
                path,
                count=1,
                flags=re.IGNORECASE,
            )
            target = urlunsplit((parts.scheme, parts.netloc, localized_path, parts.query, parts.fragment))
        elif "/ww/en/" in path.lower():
            localized_path = re.sub(r"/ww/en/", "/cn/zh/", path, count=1, flags=re.IGNORECASE)
            target = urlunsplit((parts.scheme, parts.netloc, localized_path, parts.query, parts.fragment))

    elif host.endswith("siemens.com.cn"):
        # Siemens China's service community is already in Chinese.
        pass

    elif host.endswith("siemens.com"):
        if "/cs/cn/zh/" in path.lower():
            pass
        elif "g120c" in details:
            target = "https://support.industry.siemens.com/cs/attachments/109744756/G120C_FSD_F_cmpct_op_instr_1116_zh-CHS.pdf"
            note = "已切换为西门子官方中文版 G120C 简明操作说明；该版本对应 FSD–FSF 外形尺寸，请核对具体机架及固件版本。"
        elif "mm440" in details or "mm4" in details:
            target = "https://support.industry.siemens.com/cs/attachments/17142454/MM440_OPI_cn.pdf"
            note = "已切换为西门子官方中文版 MM440 操作说明书；原英文专项故障说明不一定有同版中文件，请按故障编号核对。"
        else:
            target = _SIEMENS_CHINESE_SUPPORT
            note = "未确认存在同版中文版原件，已转到西门子中文技术支持入口；可按型号、故障编号或原资料编号检索。"

    elif ("siemens" in details or "sinamics" in details) and "gh180" in details:
        target = _SIEMENS_CHINESE_SUPPORT
        note = "原来源为英文资料或第三方镜像，已切换到西门子中文技术支持入口；可按 GH180、6SR5 或资料编号检索。"

    elif host.endswith("abb.com") or host.endswith("abb.com.cn"):
        if "acs580" in details:
            target = "https://library.e.abb.com/public/2aca7fc08722463ca4969d62ae69893e/3AXD50000016430_ZH_ACS580_FW_H_A5.pdf"
            note = "已切换为 ABB 官方中文版 ACS580 固件手册；请核对中文版本修订号和控制程序版本。"
        elif "acs880" in details and ("linklist" in details or "硬件" in details or "3axd50000009104" in details):
            target = "https://library.e.abb.com/public/0db6ca82dd714c29b7ab993c8216da55/ACS880-01_HW_CN_revB.pdf"
            note = "已切换为 ABB 官方中文版 ACS880-01 硬件手册（资料代码 3AXD50000009104）；仅适用于 ACS880-01。"
        elif "acs880" in details:
            target = _ABB_CHINESE_DRIVES
            note = "未确认原固件手册存在可直接访问的同版中文 PDF，已转 ABB 中文传动资料入口。可在 ABB 资料库检索 ACS880 基本控制程序固件手册，中文资料代码 3AXD50000009105；须核对控制单元和固件版本。"
        else:
            target = _ABB_CHINESE_DRIVES
            note = "已切换到 ABB 中文传动官网；请按完整型号进入产品资料栏目查询。"

    elif host.endswith("danfoss.com"):
        if "fc360" in details and ("diagnostic" in details or "troubleshooting" in details or "en-001301" in details):
            target = "https://assets.danfoss.com/documents/270655/AQ275643041267zh-CN1201.pdf"
            note = "已换成丹佛斯官方中文版 FC360 快速指南（含诊断和故障排除章节）；中文资料修订版为 MG06A841，请核对设备版本。"
        elif "fc360" in details and ("quick guide" in details or "en-000201" in details):
            target = "https://assets.danfoss.com/documents/270636/AQ275643041267zh-CN0201.pdf"
            note = "已换成丹佛斯官方中文版 FC360 快速指南；请核对手册修订版。"
        elif "fc302" in details or "fc301" in details or "aq267037727118" in details:
            target = "https://www.danfoss.com/zh-cn/products/dds/low-voltage-drives/vlt-drives/vlt-automationdrive-fc-301-fc-302/"
            note = "已切换到丹佛斯 FC301/FC302 中文产品与文档页面，可在资料区域查找对应中文手册。"

    elif host.endswith("inovance.eu") or host.endswith("inovance.com"):
        if "md520" in details:
            target = "https://www.inovance.com/product/details?productId=320"
            note = "已切换到汇川 MD520 中文产品页；可在“资料下载”区域选择中文版文档。"
        else:
            target = "https://www.inovance.com/"
            note = "原链接为英文资料页或海外站点，已切换到汇川技术中文官网；请按设备系列进入产品和资料下载栏目。"

    elif host.endswith("invt.com") and not host.endswith("invt.com.cn"):
        if "gd200a" in details:
            target = "https://www.invt.com.cn/product-detail-1013-27.html"
            note = "已切换到英威腾 GD200A 中文产品页，可在资料下载/服务支持区域查找中文版手册。"
        else:
            target = "https://www.invt.com.cn/"
            note = "已切换到英威腾中文官网。"

    elif host.endswith("rockwellautomation.com"):
        target = _ROCKWELL_CHINESE_LIBRARY
        publication = re.search(
            r"\b(?:750-(?:PM|RM)\d{3}|6000-(?:TD|UM|IN)\d{3}[A-Z]?|7000-(?:TG|UM)\d{3}[A-Z]?)\b",
            f"{context} {raw}",
            re.IGNORECASE,
        )
        if publication:
            note = f"未核实到与原英文修订版一致的中文版 PDF，已切换到罗克韦尔中文文献库；请搜索出版号 {publication.group(0).upper()} 并核对修订号。"
        else:
            note = "已切换到罗克韦尔中文文献库，可按产品型号或出版号查找中文资料。"

    # English third-party pages can bypass the manufacturer-host branches above.
    # Use the brand carried by the catalog row to send them to a Chinese official portal.
    if target == raw:
        english_marker = bool(re.search(
            r"(?:/en(?:-us|-gb)?/|/fr/|/de/|(?:^|[_/-])en(?:[_/-]|$)|english)",
            f"{host}{path}".lower(),
        ))
        if english_marker:
            if "abb" in details:
                target = _ABB_CHINESE_DRIVES
                note = "原来源为英文或第三方页面，已切换到 ABB 中文传动资料入口；请按设备型号和原资料标题检索。"
            elif "siemens" in details or "sinamics" in details:
                target = _SIEMENS_CHINESE_SUPPORT
                note = "原来源为英文或第三方页面，已切换到西门子中文技术支持入口；请按型号和资料编号检索。"
            elif "danfoss" in details or "vlt" in details:
                target = _DANFOSS_CHINESE_DOWNLOADS
                note = "原来源为英文或第三方页面，已切换到丹佛斯中文资料下载中心；请按产品系列和资料编号检索。"
            elif "inovance" in details or "汇川" in details:
                target = "https://www.inovance.com/"
                note = "原来源为英文或第三方页面，已切换到汇川技术中文官网。"
            elif "invt" in details or "英威腾" in details:
                target = "https://www.invt.com.cn/"
                note = "原来源为英文或第三方页面，已切换到英威腾中文官网。"
            elif "rockwell" in details or "powerflex" in details or re.search(r"\bAB\b", context, re.IGNORECASE):
                target = _ROCKWELL_CHINESE_LIBRARY
                note = "原来源为英文或第三方页面，已切换到罗克韦尔中文文献库；请按型号或出版号检索。"
            elif "schneider" in details or "施耐德" in details or "altivar" in details:
                target = "https://www.se.com/cn/zh/"
                note = "原来源为英文或第三方页面，已切换到施耐德电气中国官网。"

    is_chinese = (
        target != raw
        or "/cn/zh/" in target.lower()
        or "/zh-cn/" in target.lower()
        or ".com.cn/" in target.lower()
        or "zh-cn" in target.lower()
        or "_zh_" in target.lower()
        or "_cn." in target.lower()
        or "/tw/zh/" in target.lower()
        or "schneider-electric.cn/zh/" in target.lower()
    )
    label = "打开厂家中文版资料 ↗" if is_chinese else "打开原始资料 ↗"
    if target != raw and (
        any(
            marker in target.lower()
            for marker in (
                "literature-library.html",
                "product/details",
                "invt.com.cn/",
                "support.industry.siemens.com/cs/cn/zh/",
                "new.abb.com/drives/zh",
                "danfoss.com/zh-cn/service-and-support/downloads/",
                "www.inovance.com/",
            )
        )
        or target.rstrip("/") in {
            _SCHNEIDER_CHINESE_DOWNLOADS.rstrip("/"),
            "https://www.se.com/cn/zh",
        }
    ):
        label = "打开厂家中文资料入口 ↗"
    return target, label, note


_DRIVE_ENGLISH_TERMS = (
    ("MICROMASTER 440 Operating Instructions", "MICROMASTER 440 操作说明书"),
    ("SINAMICS G120C Operating Instructions", "SINAMICS G120C 操作说明书"),
    ("VLT AutomationDrive", "VLT AutomationDrive 系列变频器"),
    ("Diagnostics and Troubleshooting Guide", "故障诊断与排查指南"),
    ("Troubleshooting Guide", "故障排查指南"),
    ("Warning and Alarm Code List", "警告和报警代码表"),
    ("Operating Instructions", "操作说明书"),
    ("Operating Guide", "操作指南"),
    ("Quick Guide", "快速指南"),
    ("Primary Control Program", "基本控制程序"),
    ("Firmware Manual", "固件手册"),
    ("Fault tracing", "故障追踪"),
    ("Warning messages", "警告信息"),
    ("Medium Voltage", "中压"),
    ("Air-Cooled", "风冷型"),
    ("Perfect Harmony", "完美谐波系列"),
    ("Simply Start", "简易启动"),
    ("Diag\\. data", "诊断数据"),
    ("Diagnostics", "诊断"),
    ("Fault Queue", "故障队列"),
    ("Gate or System Test", "门极或系统测试"),
    ("System Fault", "系统故障"),
    ("Power Cell Fault", "功率单元故障"),
    ("Live zero error", "模拟量零点监测异常"),
    ("Live zero", "模拟量零点监测"),
    ("DC link overvoltage warning", "直流母线过压警告"),
    ("DC link undervoltage warning", "直流母线欠压警告"),
    ("DC not charged", "直流母线未充电"),
    ("DC overvoltage", "直流过压"),
    ("DC undervoltage", "直流欠压"),
    ("Inverter Overtemperature", "变频器过温"),
    ("Inverter I2t", "变频器 I²t 过载"),
    ("Motor Overtemperature", "电机过温"),
    ("No motor", "未接电机"),
    ("U phase loss", "U 相缺失"),
    ("V phase loss", "V 相缺失"),
    ("W phase loss", "W 相缺失"),
    ("Earth \\(ground\\) fault", "接地故障"),
    ("Earth leakage", "接地漏电"),
    ("Earth Fault", "接地故障"),
    ("Mains Overvoltage", "电源过压"),
    ("Overvoltage warning", "过压警告"),
    ("Undervoltage warning", "欠压警告"),
    ("overvoltage", "过压"),
    ("undervoltage", "欠压"),
    ("phase loss", "缺相"),
    ("Warning", "警告"),
    ("Alarm", "报警"),
    ("Trip lock", "跳闸锁定"),
    ("Fault", "故障"),
    ("Frame", "机架"),
)


def _translate_drive_visible_text(value):
    """Translate English descriptive phrases while preserving model names and fault codes."""
    if isinstance(value, str):
        result = value
        for english, chinese in _DRIVE_ENGLISH_TERMS:
            result = re.sub(english, chinese, result, flags=re.IGNORECASE)
        return result
    if isinstance(value, list):
        return [_translate_drive_visible_text(item) for item in value]
    if isinstance(value, dict):
        return {key: _translate_drive_visible_text(item) for key, item in value.items()}
    return value


def _localize_drive_source(item: dict, url_key: str) -> dict:
    """Return a catalog item with Chinese links and Chinese-facing source labels."""
    row = dict(item)
    model_values = row.get("models", [])
    model_text = " ".join(str(x) for x in model_values if x) if isinstance(model_values, list) else str(model_values or "")
    context = " ".join(
        str(value)
        for value in (
            row.get("brand", ""),
            row.get("series", ""),
            model_text,
            row.get("model", ""),
            row.get("title", ""),
            row.get("kind", ""),
            row.get("source_title", ""),
            row.get(url_key, ""),
        )
        if value
    )
    localized, label, note = _chinese_source_link(row.get(url_key, ""), context)
    row[url_key] = localized
    row[f"{url_key}_label"] = label
    if note:
        row[f"{url_key}_note"] = note

    # Translate English fragments in the visible titles, symptoms and explanations.
    for key in ("title", "symptom", "note", "notes", "finding", "repair", "verification", "site_priority", "possible_causes", "checks"):
        if key in row:
            original_value = row[key]
            translated_value = _translate_drive_visible_text(original_value)
            if key == "title" and translated_value != original_value:
                row.setdefault("title_original", original_value)
            row[key] = translated_value
    if row.get("code"):
        row["code_label"] = _translate_drive_visible_text(str(row["code"]))

    brand = str(row.get("brand", "") or "")
    brand_labels = {
        "施耐德": "施耐德电气",
        "西门子": "西门子",
        "ABB": "ABB",
        "丹佛斯": "丹佛斯",
        "汇川": "汇川技术",
        "英威腾": "英威腾",
        "AB": "罗克韦尔自动化（AB）",
        "Rockwell Automation / AB": "罗克韦尔自动化（AB）",
    }
    brand_label = brand_labels.get(brand)
    if not brand_label:
        details = context.lower()
        brand_label = next(
            (name for token, name in (
                ("schneider", "施耐德电气"), ("altivar", "施耐德电气"),
                ("siemens", "西门子"), ("sinamics", "西门子"),
                ("abb", "ABB"), ("danfoss", "丹佛斯"), ("vlt", "丹佛斯"),
                ("inovance", "汇川技术"), ("invt", "英威腾"),
                ("rockwell", "罗克韦尔自动化（AB）"), ("powerflex", "罗克韦尔自动化（AB）"),
            ) if token in details),
            "厂家",
        )

    # Original source names remain available for traceability, while the public card
    # displays a Chinese label instead of an English-only manufacturer page title.
    source_title = str(row.get("source_title", "") or "")
    if source_title and re.search(r"[A-Za-z]{4,}", source_title):
        row["source_title_original"] = source_title
        row["source_title"] = (
            f"{brand_label}官方中文版资料"
            if label == "打开厂家中文版资料 ↗"
            else f"{brand_label}中文资料入口"
        )

    translated_titles = {
        "Goodrive200A VFD Operation Manual V2.9": "英威腾 Goodrive200A 变频器操作手册 V2.9（中文资料入口）",
        "ACS880 Primary Control Program Firmware Manual": "ABB ACS880 基本控制程序固件手册（中文资料入口）",
        "PowerFlex 750-Series AC Drives Programming Manual 750-PM001": "罗克韦尔 PowerFlex 750 系列交流变频器编程手册 750-PM001（中文资料入口）",
        "PowerFlex 750-Series Reference Manual 750-RM002": "罗克韦尔 PowerFlex 750 系列参考手册 750-RM002（中文资料入口）",
        "Rockwell Medium Voltage AC Drives官方文档中心": "罗克韦尔中压交流变频器中文文献入口",
        "VLT AutomationDrive FC 360 Diagnostics and Troubleshooting Guide MG06A802（官方PDF）": "丹佛斯 FC360 中文故障诊断资料（原资料编号 MG06A802）",
        "FC360 Diagnostics and Troubleshooting Guide MG06A802（官方PDF，故障码表）": "丹佛斯 FC360 中文故障诊断资料 MG06A802（包含故障码表）",
        "VLT AutomationDrive FC 360 Quick Guide（官方PDF）": "丹佛斯 FC360 中文快速指南",
        "PowerFlex 6000G Firmware, Parameters, and Troubleshooting Manual 6000-TD004E-EN-P（官方PDF）": "罗克韦尔 PowerFlex 6000G 固件、参数与故障排查手册 6000-TD004（中文资料入口）",
        "PowerFlex 6000G Medium Voltage VFD User Manual 6000-UM002H-EN-P（2024-08官方PDF）": "罗克韦尔 PowerFlex 6000G 中压变频器用户手册 6000-UM002（中文资料入口）",
        "PowerFlex 6000 Medium Voltage VFD Commissioning Manual 6000-IN007B-EN-P（官方PDF）": "罗克韦尔 PowerFlex 6000 中压变频器调试手册 6000-IN007（中文资料入口）",
        "PowerFlex 7000 B框架ForGe控制用户手册 7000-UM150": "罗克韦尔 PowerFlex 7000 B框架 ForGe 控制用户手册 7000-UM150（中文资料入口）",
        "PowerFlex 7000 Medium Voltage AC Drive Troubleshooting Guide 7000-TG002（仅候选系列适用）": "罗克韦尔 PowerFlex 7000 中压变频器故障排查指南 7000-TG002（中文文献库入口）",
        "Rockwell Automation PowerFlex 755 官方产品与技术文档入口": "罗克韦尔 PowerFlex 755 中文产品与技术文档入口",
        "汇川 MD290 产品样本接线图（官方 Inovance Europe 产品手册；端子布局仅作接线索引）": "汇川 MD290 产品样本与接线图（中文官网资料入口；端子布局仅作接线索引）",
        "GH180 Type 6SR5风冷机操作手册 A5E39390112（第三方镜像）": "西门子 GH180 6SR5 风冷型变频器操作手册 A5E39390112（中文资料入口）",
        "SINAMICS Perfect Harmony GH180 Type 6SR5 Air-Cooled Operating Instructions A5E39390112（第三方镜像）": "西门子 SINAMICS GH180 6SR5 风冷型操作说明书 A5E39390112（中文资料入口）",
        "ATV600 英文编程手册（官方 V14，EAV64318，2026-05）": "ATV600 中文编程手册（官方中文版 V12，EAV64324；与英文 V14 版本不同）",
        "ATV900 英文编程手册（官方 V14，NHA80757，2026-05）": "ATV900 中文编程手册（官方中文版 NHA80762；请核对版本）",
        "ABB ACS880 Primary Control Program Firmware Manual（英文，控制宏/端子定义须匹配固件）": "ABB ACS880 基本控制程序固件手册（中文资料入口；核对控制宏、端子和固件版本）",
        "PowerFlex 750-Series AC Drives Programming Manual（官方文档检索入口）": "罗克韦尔 PowerFlex 750 系列交流变频器编程手册（中文文献库入口）",
        "PowerFlex 750-Series AC Drives Programming Manual 750-PM001（官方PDF，含故障诊断）": "罗克韦尔 PowerFlex 750 系列交流变频器编程手册 750-PM001（中文文献库入口）",
        "PowerFlex 750-Series AC Drives Reference Manual 750-RM002（官方PDF）": "罗克韦尔 PowerFlex 750 系列参考手册 750-RM002（中文文献库入口）",
        "PowerFlex 7000 Medium Voltage AC Drive Troubleshooting Guide 7000-TG002（仅候选系列适用）": "罗克韦尔 PowerFlex 7000 中压变频器故障排查指南 7000-TG002（中文文献库入口）",
        "PowerFlex 7000 Medium Voltage AC Drives官方技术文档中心（含6000/7000资料）": "罗克韦尔 PowerFlex 7000 中压变频器中文技术文档入口（含6000/7000资料）",
        "Rockwell PowerFlex 6000/7000 Medium Voltage AC Drives官方文档中心": "罗克韦尔 PowerFlex 6000/7000 中压变频器中文文献入口",
        "PowerFlex 6000G Firmware, Parameters, and Troubleshooting Manual 6000-TD004E-EN-P（官方PDF）": "罗克韦尔 PowerFlex 6000G 固件、参数与故障排查手册 6000-TD004（中文文献库入口）",
        "PowerFlex 6000G Medium Voltage VFD User Manual 6000-UM002H-EN-P（2024-08官方PDF）": "罗克韦尔 PowerFlex 6000G 中压变频器用户手册 6000-UM002（中文文献库入口）",
        "PowerFlex 6000 Medium Voltage VFD Commissioning Manual 6000-IN007B-EN-P（官方PDF）": "罗克韦尔 PowerFlex 6000 中压变频器调试手册 6000-IN007（中文文献库入口）",
        "GD200A 系列变频器用户手册 V2.7（英威腾官方PDF）": "英威腾 GD200A 系列变频器用户手册 V2.7（中文资料入口）",
        "MD520 通用变频器安装指南（汇川官方 PDF，英文）": "汇川 MD520 通用变频器安装指南（中文资料入口；原资料为英文版）",
        "MD290 产品样本接线图（官方 Inovance Europe 产品手册；端子布局仅作接线索引）": "汇川 MD290 产品样本与接线图（中文官网资料入口；端子布局仅作接线索引）",
        "Siemens ProductCERT：GH180安全公告（覆盖6SR5订货号家族）": "西门子 GH180 产品安全公告（中文技术支持入口）",
    }
    title = str(row.get("title", "") or "")
    title_original = str(row.get("title_original") or title)
    if title_original in translated_titles:
        row["title_original"] = title_original
        row["title"] = translated_titles[title_original]
    elif title != title_original:
        row["title_original"] = title_original
    return row


@public.get("/api/drive-research")

def _without_external_source_links(item: dict) -> dict:
    """Keep source records private to the repository; never expose case URLs via the public API."""
    public_item = dict(item)
    for key in list(public_item):
        if key == "source" or key.startswith("source_") or key == "url" or key.startswith("url_"):
            public_item.pop(key, None)
    return public_item


def drive_research() -> JSONResponse:
    """Model-specific field-drive manuals and sourced fault guidance for the public query page."""
    try:
        research_path = data_file(settings.data_dir, "research/coal_prep_drive_research.json")
        fleet_path = data_file(settings.data_dir, "drive_models_catalog.json")
        research = json.loads(research_path.read_text(encoding="utf-8"))
        fleet = json.loads(fleet_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("drive research catalog unavailable: %s", exc)
        raise HTTPException(503, "现场变频器资料库暂不可用，请稍后重试")
    manuals = research.get("manuals", [])
    cases = research.get("fault_cases", [])
    equipment = fleet.get("equipment", [])
    if not isinstance(manuals, list) or not isinstance(cases, list) or not isinstance(equipment, list):
        raise HTTPException(503, "现场变频器资料库格式不正确")
    manuals = [_localize_drive_source(item, "url") for item in manuals if isinstance(item, dict)]
    cases = [_localize_drive_source(item, "source") for item in cases if isinstance(item, dict)]
    try:
        archive_path = data_file(settings.data_dir, "cases/public_inverter_cases.jsonl")
        archive_rows = load_public_cases(archive_path)
    except (OSError, ValueError) as exc:
        log.warning("public inverter case archive unavailable: %s", exc)
        raise HTTPException(503, "故障案例库暂不可用，请检查资料文件")
    archive = []
    for item in archive_rows:
        archive.append(
            _localize_drive_source({
                "case_id": item.get("case_id", ""),
                "brand": item.get("brand", ""),
                "series": item.get("series", ""),
                "model": item.get("model", ""),
                "models": [x for x in (item.get("series", ""), item.get("model", "")) if x],
                "code": item.get("code", ""),
                "title": item.get("title", ""),
                "symptom": item.get("symptom", ""),
                "possible_causes": [item.get("finding", "")] if item.get("finding") else [],
                "checks": item.get("checks", []),
                "finding": item.get("finding", ""),
                "repair": item.get("repair", ""),
                "verification": item.get("verification", ""),
                "grade": item.get("evidence_grade", "C"),
                "source": item.get("source_url", ""),
                "source_title": item.get("source_title", ""),
                "source_date": item.get("source_date", ""),
                "note": item.get("notes", ""),
                "site_priority": item.get("site_priority", ""),
                "application_tags": item.get("application_tags", []),
                "finding_status": item.get("finding_status", ""),
            }, "source")
        )
    # The raw JSON/JSONL files retain provenance URLs for maintainers, but public
    # fault-diagnosis and case-library responses intentionally contain no external links.
    cases = [_without_external_source_links(item) for item in cases]
    archive = [_without_external_source_links(item) for item in archive]
    return JSONResponse(
        {
            "equipment": equipment,
            "manuals": manuals,
            "fault_cases": cases,
            "case_archive": archive,
            "collection_gaps": research.get("collection_gaps", []),
            "evidence_levels": research.get("evidence_levels", {}),
            "counts": {"manuals": len(manuals), "fault_cases": len(cases), "case_archive": len(archive), "models": len(equipment)},
        },
        headers={"Cache-Control": "no-store"},
    )


@public.get("/api/docs/{doc_id}/files/{name}")
def doc_file(doc_id: str, name: str) -> FileResponse:
    """Drawings and other attachments are shown to the people who run a query, so they are public."""
    try:
        path, media = store.file_path(doc_id, name)
    except KeyError:
        raise HTTPException(404, "文件不存在")
    return FileResponse(
        path,
        media_type=media,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "public, max-age=3600"},
        content_disposition_type="inline",
    )


def _plan_prompt(need: str, plan: dict, notes: list[dict], series_id: str | None) -> str:
    parts = [f"<requirement>\n{need}\n</requirement>"]
    if series_id:
        parts.append(f"用户选择的设备系列：{series_id}")
    parts.append(f"<template>\n{plans.for_prompt(plan, compact=settings.small_model)}\n</template>")
    if notes:
        manual = json.dumps(
            [{"title": n["title"], "type": n["kind_label"], "page": n["page"], "content": n["snippet"]} for n in notes],
            ensure_ascii=False,
            indent=1,
        )
        parts.append(f"<manual>\n{manual}\n</manual>")
    parts.append("请按规则给出针对这个需求的改造方案。")
    return "\n\n".join(parts)


@public.get("/api/flows")
def flows_list(q: str = "", category: str = "", group: str = "") -> list[dict]:
    """Troubleshooting flows by symptom: with q the best matches first, without q all of them (optionally one menu group)."""
    return flows.search(q.strip()[:200], category.strip()[:20], 300 if not q.strip() else 8, group.strip()[:20])


@public.get("/api/flows/groups")
def flows_groups() -> list[dict]:
    """The menu: which groups there are and how many flows each holds."""
    return flows.groups()


@public.get("/api/flows/{flow_id}")
def flows_get(flow_id: str) -> dict:
    try:
        return flows.get(flow_id)
    except KeyError:
        raise HTTPException(404, "没有这个排查流程")


class FlowFeedback(BaseModel):
    node: str = ""
    helped: bool = True


@public.post("/api/flows/{flow_id}/feedback")
def flows_feedback(flow_id: str, body: FlowFeedback, request: Request) -> dict:
    """Did the conclusion solve it? Only counted, never shown with a name; the admin sees which flows work."""
    _check_rate(request)
    try:
        flows.get(flow_id)
    except KeyError:
        raise HTTPException(404, "没有这个排查流程")
    events.add("flow", flow_id, body.node[:20], "", body.helped)
    return {"ok": True}


@public.post("/api/plan")
async def retrofit_plan(request: Request, need: str = Form(""), series: str = Form("")) -> JSONResponse:
    """Step-by-step method for a retrofit request: a template always; a model tailors it when one is configured."""
    _check_rate(request)
    need = need.strip()[:1500]
    if len(need) < 2:
        raise HTTPException(400, "请描述你要做的改造，例如：把一台排水泵改成恒液位 PID 控制")
    series_id = kb.resolve_series(series) if series else None
    ranked = plans.match(need)
    if not plans.generic and not ranked:
        raise HTTPException(503, "改造方案库没有加载")
    chosen = [p for p, _ in ranked] or [plans.generic]
    primary = chosen[0]
    warnings: list[str] = []

    # the request's own words by text match, the template's manual terms (PID, 睡眠, Modbus…) by parameter-name match
    notes = await run_in_threadpool(
        _site_search, [], [], need, series_id, 3 if settings.small_model else 5, primary.get("manual_terms", [])
    )

    answer, mode = "", "template"
    if llm.enabled:
        try:
            answer = await llm.chat(
                PLAN_SMALL_SYSTEM_PROMPT if settings.small_model else PLAN_SYSTEM_PROMPT,
                _plan_prompt(need, primary, notes, series_id),
                None, "image/jpeg", 1800 if settings.small_model else 3000,
            )
            mode = "template+llm" if answer else "template"
        except LLMError as exc:
            log.warning("plan generation failed: %s", exc)
            warnings.append("大模型暂时不可用，已显示方案模板。")
    if not ranked:
        warnings.append("没有找到完全对应的专用模板，下面是通用改造流程；描述得更具体（设备、控制量、品牌型号）会更准。")

    return JSONResponse(
        {
            "mode": mode,
            "need": need,
            "series": series_id,
            "generic": not ranked,
            "plans": [plans.for_user(p) for p in chosen],
            "answer": answer,
            "notes": notes,
            "safety": SAFETY_NOTE,
            "warnings": warnings,
        }
    )


def _conversation_fallback(entries: list[dict], notes: list[dict], fams: list[dict]) -> str:
    """Compact local-mode reply that preserves the one-question conversation rhythm."""
    lines: list[str] = []
    if entries:
        e = entries[0]
        origin = {"case": "本厂已审核案例", "auto": "手册自动提取条目（建议核对原页）"}.get(e.get("origin"), "知识库条目")
        lines.append(f"**本轮判断**：目前最相关的是 {e.get('series', '')} 系列 {e.get('code', '')} {e.get('name', '')}（{origin}）。这只是优先核对线索，不代表已确认根因。")
        if e.get("cause"):
            lines.append(f"**资料记载的可能原因**：{e['cause'][:500]}")
        if e.get("remedy"):
            lines.append(f"**资料记载的处理方向**：{e['remedy'][:500]}")
    else:
        lines.append("**本轮判断**：当前知识库没有找到能直接对应本次现象的故障条目，下面只给出通用排查方向，不能当作已确认结论。")

    if notes:
        n = notes[0]
        where = f" · 第{n['page']}页" if n.get("page") else ""
        lines.append(f"**相关本厂资料**：{n.get('title', '现场资料')}（{n.get('trust_label', n.get('kind_label', '资料'))}；{n.get('applicability_label', n.get('model_scope', '型号范围待核对'))}）{where}：{str(n.get('snippet', ''))[:240]}")

    question = ""
    if fams:
        f = fams[0]
        if f.get("title"):
            lines.append(f"**通用排查经验**（非具体型号手册）：{f['title']}。")
        causes = f.get("causes") or []
        if causes:
            lines.append(f"优先核对：{causes[0].get('c', '')}。判断方法：{causes[0].get('tell', '')}")
        steps = f.get("steps") or []
        if steps:
            lines.append(f"建议先做：{steps[0]}")
        asks = f.get("ask") or []
        if asks:
            question = str(asks[0]).strip()
    if not question:
        question = "故障是在启动、加速、恒速还是减速阶段出现的？"
    lines.append(f"**下一步只确认一件事**：{question}")
    return "\n\n".join(lines)


@public.post("/api/diagnose")
async def diagnose(
    request: Request,
    code: str = Form(""),
    series: str = Form(""),
    note: str = Form(""),
    equipment: str = Form(""),
    image: UploadFile | None = File(None),
    conversation_mode: bool = Form(False),
    conversation_history: str = Form(""),
) -> JSONResponse:
    _check_rate(request)
    code, note = code.strip()[:200], note.strip()[:1000]
    series_id = kb.resolve_series(series) if series else None
    device = None
    if equipment.strip():
        try:
            device = equip.get(equipment.strip())
        except KeyError:
            device = None
    if device and not series_id and device.get("series"):
        series_id = kb.resolve_series(device["series"])
    warnings: list[str] = []
    # If the user did not select a series or equipment record, infer it only
    # from an explicit model alias present in the entered code/symptom text.
    # A deliberate UI selection or equipment binding always takes precedence.
    inferred_series = False
    if not series_id:
        detected_series = kb.resolve_series(f"{code} {note}")
        if detected_series:
            series_id = detected_series
            inferred_series = True
            warnings.append(f"已从输入内容识别到设备系列：{series_id}。如型号不符，请手动选择正确系列。")
    image_reading: dict | None = None
    img_bytes: bytes | None = None
    img_mime = "image/jpeg"

    if image is not None and image.filename:
        raw = await image.read(int(settings.max_image_mb * 1024 * 1024) + 1)
        if len(raw) > settings.max_image_mb * 1024 * 1024:
            raise HTTPException(413, f"图片太大（上限 {settings.max_image_mb:g} MB）")
        if raw:
            img_bytes, img_mime = _prepare_image(raw)

    if not code and not img_bytes and not note:
        raise HTTPException(400, "请输入故障代码或上传照片")

    codes, approx = kb.extract_codes(code, series_id)
    # A dedicated code field may contain a valid code not yet present in the
    # built-in PSV tables (for example Siemens F0022 in the public case archive).
    # Preserve that exact token for document search; never fuzzy-correct it.
    # Keep every well-formed token entered in the dedicated code field.
    # A mixed input may contain one code present in the PSV tables and another
    # known only to the site/public-case archive; dropping the latter would make
    # retrieval depend on whether the first token happened to be in the KB.
    explicit_tokens = _explicit_code_tokens(code)
    known_tokens = {_code_identity(item) for item in codes + approx}
    for token in explicit_tokens:
        key = _code_identity(token)
        if key not in known_tokens:
            codes.append(token)
            known_tokens.add(key)
    # Fault codes are often embedded in the user's symptom description rather than the dedicated code field.
    note_codes, _ = kb.extract_codes(
        note, series_id, allow_bare_numbers=False
    )  # avoid treating years/voltages/frequencies in symptoms as numeric fault codes
    _append_unique_codes(codes, note_codes)
    # Some brands use meaningful dotted numeric subcodes (for example MD520
    # E002.1). Keep them when explicitly introduced as an alarm/fault code even
    # when that exact code exists only in the public/site case archive, not the PSV KB.
    _append_unique_codes(codes, _labelled_dotted_code_tokens(note))

    # --- read the photo -------------------------------------------------
    if img_bytes:
        if not llm.can_see:
            if ocr.status()["images"]:
                try:
                    text = await asyncio.to_thread(ocr.ocr_bytes, img_bytes)
                except Exception as exc:
                    log.warning("photo OCR failed: %s", exc)
                    text = ""
                found, near = kb.extract_codes(text, series_id)
                _append_unique_codes(found, _dotted_numeric_code_tokens(text))
                got_any = bool(found or near)
                _append_unique_codes(codes, found)
                _append_unique_codes(approx, near)
                image_reading = {"description": "（文字识别）" + " ".join(text.split())[:120], "codes": found or near} if text else None
                if not got_any:
                    warnings.append("没有从照片里认出库中有的故障代码，请对准面板再拍一张，或手动输入代码。")
            else:
                warnings.append("当前没有配置能看图的大模型，也没有安装文字识别，无法识别照片，请手动输入面板上的故障代码。")
        else:
            try:
                text = await llm.chat("你是工业设备铭牌与面板读取助手。", IMAGE_PROMPT, img_bytes, img_mime, 400)
                image_reading = parse_json_object(text) or None
            except LLMError as exc:
                log.warning("image reading failed: %s", exc)
                warnings.append("照片识别失败，请手动输入故障代码。")
            if image_reading:
                recognized_codes = " ".join(str(c) for c in image_reading.get("codes", []))
                found, near = kb.extract_codes(recognized_codes, series_id)
                # The vision model has already isolated the panel's code field;
                # preserve its well-formed tokens even when they are absent from PSV.
                _append_unique_codes(found, _explicit_code_tokens(recognized_codes))
                _append_unique_codes(codes, found)
                _append_unique_codes(approx, near)
                if not series_id:
                    series_id = kb.resolve_series(str(image_reading.get("brand_series", "")))

    use_codes = codes or approx
    code_entries: list = []
    codes_missing_in_series: list[str] = []
    for fault_code in use_codes:
        hits = kb.lookup(fault_code, series_id, strict=bool(series_id))
        if series_id and not any(entry.series == series_id for entry in hits):
            codes_missing_in_series.append(fault_code)
        code_entries += hits
    # Apply source precedence only after exact code + series matching.
    # Pending cases are excluded by entry_objects(); approved cases follow curated manuals.
    code_entries = _rank_code_entries(code_entries, note, series_id)
    ambiguous_codes = _ambiguous_code_candidates(code_entries, series_id)
    if ambiguous_codes:
        summaries = []
        for item in ambiguous_codes:
            models = "、".join(
                f"{candidate['brand'] + '/' if candidate['brand'] else ''}{candidate['series']}"
                for candidate in item["candidates"]
            )
            summaries.append(f"{item['code']}（{models}）")
        warnings.append(
            "检测到跨品牌/系列同码：" + "；".join(summaries)
            + "。当前未选择明确型号，结果仅供候选参考；请核对设备铭牌后再采用参数和维修步骤。"
        )
    entries = list(code_entries)
    if note:
        # Symptoms complement code lookup: a correct code can still have several possible
        # causes, and the user's wording may point to a more relevant entry.
        entries += kb.search_text(note, series_id, limit=5)
    seen, unique = set(), []
    for e in entries:
        key = (e.series, e.code, e.id)
        if key not in seen:
            seen.add(key)
            unique.append(e)
    # Keep exact-code hits ahead of symptom-only matches. The code_entries were
    # appended first; globally promoting every case used to bury exact model/code hits.
    entry_dicts = [e.to_dict() for e in unique[: 4 if settings.small_model else 12]]

    if codes_missing_in_series:
        codes_text = "、".join(codes_missing_in_series)
        warnings.append(
            f"所选系列 {series_id} 中没有故障码 {codes_text} 的匹配条目；"
            "为避免误用其他系列的参数和维修步骤，已停止跨系列自动匹配。请核对铭牌型号或取消系列筛选后再查。"
        )

    # --- site knowledge (admin-entered notes, drawings, PDF manual pages) ---
    query_text = " ".join(x for x in [code, note, (image_reading or {}).get("description", "")] if x)
    site_code_entries = [entry.to_dict() for entry in code_entries[: 4 if settings.small_model else 12]]
    site_notes = await run_in_threadpool(_site_search, use_codes, site_code_entries, query_text, series_id, 3 if settings.small_model else 5)
    fams = expert.classify(use_codes, entry_dicts, " ".join(x for x in [note, (image_reading or {}).get("description", "")] if x), 1 if settings.small_model else 2)
    # Approved fault history for the selected machine gives the model useful context
    # without treating previous repairs as proof of the current cause.
    device_info = routes_equipment.device_card(equip, store, device) if device else None

    # --- compose the answer --------------------------------------------
    mode = "kb"
    answer = ""
    if llm.enabled and (entry_dicts or site_notes or use_codes or fams or note.strip()):
        try:
            history_items: list[dict] = []
            if conversation_mode and conversation_history.strip():
                try:
                    raw_history = json.loads(conversation_history)
                    if isinstance(raw_history, list):
                        history_items = [m for m in raw_history if isinstance(m, dict) and m.get("role") in ("user", "assistant")][-12:]
                except (TypeError, ValueError):
                    history_items = []
            prompt = _build_prompt(
                use_codes, entry_dicts, site_notes, note, image_reading,
                fams, device_info, history_items, ambiguous_codes,
            )
            system_prompt = SMALL_SYSTEM_PROMPT if settings.small_model else SYSTEM_PROMPT
            if conversation_mode:
                system_prompt += "\n\n" + CONVERSATION_INSTRUCTIONS
            answer = await llm.chat(system_prompt, prompt)
            mode = "kb+llm" if (entry_dicts or site_notes) else "llm-only"
        except LLMError as exc:
            log.warning("answer generation failed: %s", exc)
            warnings.append("大模型暂时不可用，已显示库中原文条目。")
    if not answer:
        if conversation_mode:
            answer = _conversation_fallback(entry_dicts, site_notes, fams)
            if not entry_dicts and not site_notes:
                mode = "none"
        elif entry_dicts or site_notes or fams:
            answer = plain_answer(entry_dicts, bool(approx and not codes), site_notes, fams, llm.enabled)
        else:
            mode = "none"
            answer = "库中没有找到对应条目。请核对面板上的代码（注意大小写和数字 1 与字母 l），并选择正确的设备系列。"

    missed = usage.record(use_codes or ([code.strip()] if code.strip() else []), series_id or "", note if not use_codes else "", mode != "none")
    if missed and missed == int(notifier.load()["events"]["misses_threshold"]):
        notifier.fire("misses", "【故障查询】有一条查询反复没查到", f"“{(use_codes or [code or note])[0]}”（系列 {series_id or '未选'}）已被查了 {missed} 次但库里没有结果，请到管理页“故障条目 → 没查到的代码”补充。")
    events.add("query", (use_codes or [code])[0] if (use_codes or code) else "", series_id or "", device["tag"] if device else "", mode != "none")
    flow_hits = flows.search(" ".join(x for x in [note, (image_reading or {}).get("description", "")] if x), "", 3) if (note.strip() or image_reading) else []
    return JSONResponse(
        {
            "mode": mode,
            "flows": flow_hits,
            "codes": use_codes,
            "approximate": bool(approx and not codes),
            "approximate_codes": approx if not codes else [],
            "series": series_id,
            "series_inferred": inferred_series,
            "ambiguous_codes": ambiguous_codes,
            "image_reading": image_reading,
            "answer": answer,
            "safety": SAFETY_NOTE,
            "entries": entry_dicts,
            "notes": site_notes,
            "expert": expert.for_user(fams),
            "equipment": device_info,
            "warnings": warnings,
        }
    )


@public.get("/api/diagnose/chat/{session_id}")
def diagnose_chat_state(session_id: str, request: Request) -> JSONResponse:
    """Resume a conversation in the same browser tab after a page reload."""
    _check_rate(request)
    session = diagnoses.get(session_id)
    if not session:
        raise HTTPException(404, "诊断会话不存在或已过期，请重新发起查询")
    device_info = None
    if session.get("equipment"):
        try:
            device = equip.get(session["equipment"])
            device_info = routes_equipment.device_card(equip, store, device)
        except KeyError:
            device_info = None
    messages = session.get("messages") or []
    last_answer = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "assistant"), "")
    return JSONResponse({
        "session_id": session_id,
        "messages": messages,
        "session_status": session.get("status", "active"),
        "answer": last_answer or "已恢复本次诊断记录，可以继续补充现场情况。",
        "codes": session.get("codes") or ([session["code"]] if session.get("code") else []),
        "series": session.get("series", ""),
        "equipment": device_info,
        "repair": session.get("repair"),
        "repair_feedback_enabled": bool(settings.cases_enabled),
        "safety": SAFETY_NOTE,
        "entries": [],
        "notes": [],
        "expert": [],
        "flows": [],
        "warnings": [],
        "mode": "conversation-resume",
    })


@public.post("/api/diagnose/chat")
async def diagnose_chat(
    request: Request,
    session_id: str = Form(""),
    code: str = Form(""),
    series: str = Form(""),
    message: str = Form(""),
    equipment: str = Form(""),
    image: UploadFile | None = File(None),
) -> JSONResponse:
    """Continue a persistent, evidence-led fault diagnosis. The session ID is an unguessable access token."""
    message = (message or "").strip()[:1000]
    code = (code or "").strip()[:200]
    session_id = (session_id or "").strip()

    session = diagnoses.get(session_id) if session_id else None
    if session_id and not session:
        raise HTTPException(404, "诊断会话不存在或已过期，请重新发起查询")
    if session and session.get("status") != "active":
        raise HTTPException(409, "这次诊断已经登记维修结果，不能继续追问")

    if session:
        stored_codes = list(dict.fromkeys(
            ([str(session.get("code", "")).strip()] if str(session.get("code", "")).strip() else [])
            + [str(x).strip() for x in (session.get("codes") or []) if str(x).strip()]
        ))
        effective_code = code or " ".join(stored_codes)
        effective_series = series or session.get("series", "")
        effective_equipment = equipment or session.get("equipment", "")
        prior_messages = session.get("messages", [])[-12:]
        prior_users = [m.get("content", "") for m in prior_messages if m.get("role") == "user"]
        initial_note = session.get("initial_note", "")
        retrieval_parts = list(dict.fromkeys([initial_note] + prior_users[-3:] + ([message] if message else [])))
        retrieval_note = "；".join(x.strip() for x in retrieval_parts if x and x.strip())[:1000]
        user_message = message or "请结合前面已经提供的信息继续分析。"
    else:
        effective_code = code
        effective_series = series
        effective_equipment = equipment
        prior_messages = []
        user_message = message or (f"请分析故障代码 {code}" if code else "请识别照片并分析故障")
        retrieval_note = message

    if not effective_code and not retrieval_note and image is None:
        raise HTTPException(400, "请先输入故障代码或描述现场现象")
    if not session:
        session_id = diagnoses.create(
            code=effective_code,
            series=effective_series,
            equipment=effective_equipment,
            initial_note=user_message,
        )

    history_json = json.dumps(prior_messages, ensure_ascii=False)
    try:
        result = await diagnose(
            request,
            code=effective_code,
            series=effective_series,
            note=retrieval_note,
            equipment=effective_equipment,
            image=image,
            conversation_mode=True,
            conversation_history=history_json,
        )
        data = json.loads(result.body.decode("utf-8"))
        saved = diagnoses.add_turn(
            session_id,
            user_message,
            data.get("answer", ""),
            codes=data.get("codes") or [],
            series=data.get("series") or effective_series,
            equipment=effective_equipment,
        )
    except Exception:
        if not prior_messages:
            diagnoses.delete(session_id)
        raise

    data.update({
        "session_id": session_id,
        "messages": saved.get("messages", []),
        "session_status": saved.get("status", "active"),
        "repair_feedback_enabled": bool(settings.cases_enabled),
    })
    return JSONResponse(data)
