"""Inverter fault-code assistant: FastAPI app serving the API, the mobile web page and the admin API."""
from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import logging
import os
import re
import tempfile
from contextlib import asynccontextmanager
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .config import BUNDLE_DIR, FROZEN, Settings, bundled_data_dir, data_file
from . import importer, llmcfg, ocr
from .accounts import PERMS, AccountError, Accounts, allowed, missing_text, required
from .audit import Audit, Events, Snapshots, Usage
from .equipment import Equipment
from .notify import Notifier, NotifyError
from .prompts import DRAWING_PROMPT, IMAGE_PROMPT, PLAN_SMALL_SYSTEM_PROMPT, PLAN_SYSTEM_PROMPT, SAFETY_NOTE, SMALL_SYSTEM_PROMPT, SYSTEM_PROMPT, plain_answer
from . import risk, routes_drawings, routes_equipment, stats
from .drawings import Drawings
from types import SimpleNamespace
from .expert import Expert
from .flows import FlowError, Flows
from .extract import (
    quality_warnings,
    guess_brand,
    LLM_PROMPT,
    LLM_SYSTEM,
    Candidates,
    detect_brand_series,
    locate_pages,
    parse_rules,
    verify_llm_entries,
)
from .kb import CATEGORIES, RESET_LABELS, KnowledgeBase, norm
from .llm import LLM, LLMError, parse_json_object
from . import autobackup as autobackup_mod
from . import expert_text, plans_text, version
from .plans import Plans
from .plans import validate as plans_validate
from .expert import validate as expert_validate
from .store import KINDS, LocalStore, StoreError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

settings = Settings()
log.info("admin features: %s", "enabled" if settings.tokens else f"DISABLED (ADMIN_TOKEN empty) {settings.admin_hint()}")
kb = KnowledgeBase(settings.data_dir, fallback_dir=bundled_data_dir() if FROZEN else None)
llmcfg.apply(settings, llmcfg.load(settings))  # options saved from the admin page win over .env
llm = LLM(settings)
expert = Expert(settings.data_dir, Path(settings.local_dir) / "expert.json")
plans = Plans(settings.data_dir, Path(settings.local_dir) / "plans.json")
flows = Flows(settings.data_dir, Path(settings.local_dir) / "flows.json")
store = LocalStore(settings.local_dir)
candidates = Candidates(settings.local_dir)
audit = Audit(settings.local_dir)
usage = Usage(settings.local_dir)
events = Events(settings.local_dir)
equip = Equipment(settings.local_dir)
drawings = Drawings(settings.local_dir)
autobackup = autobackup_mod.AutoBackup(store, version.info()["version"])
notifier = Notifier(settings.local_dir, settings.notify_hosts)
accounts = Accounts(settings.local_dir)
snaps = Snapshots(settings.local_dir)
kb.set_local(store.entry_objects())
_SERIES_META = Path(settings.local_dir) / "series_meta.json"


def _load_series_meta() -> dict:
    try:
        d = json.loads(_SERIES_META.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


kb.set_categories(_load_series_meta())

_maint_sent_day = ""


def maint_digest(now: float | None = None) -> tuple[str, str] | None:
    """Title and text of the 'service due' message, or None when nothing is due."""
    ahead = int(notifier.load()["events"]["maint_ahead"])
    rows = equip.due(ahead, now)
    hot = [a for a in risk.rank(equip.list(), equip.history(), events.read(int((now or time.time()) - 35 * 86400)), now) if a["level"] == "高"][:5]
    if not rows and not hot:
        return None
    lines = []
    for d in rows[:30]:
        left = d["days_left"]
        lines.append(f"{d['tag']} {d['name']}（{d['location'] or '位置未填'}）：" + (f"已超期 {-left} 天" if left < 0 else "今天到期" if left == 0 else f"还有 {left} 天"))
    more = f"\n……另有 {len(rows) - 30} 台" if len(rows) > 30 else ""
    text = ("\n".join(lines) + more + "\n保养后请到管理页“设备台账”点“登记已保养”。") if rows else ""
    if hot:
        text += ("\n\n" if text else "") + "重点关注：\n" + "\n".join(f"{a['tag']} {a['name']}：{'；'.join(a['reasons'][:2])}" for a in hot)
    title = f"【故障查询】{len(rows)} 台设备需要保养" if rows else f"【故障查询】{len(hot)} 台设备需要重点关注"
    return title, text


def send_maint_digest(now: float | None = None) -> bool:
    """At most one reminder per day. Returns True when something was sent."""
    global _maint_sent_day
    cfg = notifier.load()
    day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
    if not cfg["events"].get("maint", True) or day == _maint_sent_day:
        return False
    msg = maint_digest(now)
    if not msg or not (cfg["wecom"]["enabled"] or cfg["smtp"]["enabled"]):
        return False
    _maint_sent_day = day
    notifier.send(*msg)
    return True


async def _backup_loop() -> None:
    while True:
        try:
            res = await asyncio.to_thread(autobackup.tick)
            if res["made"] or res["deleted"]:
                log.info("auto backup: made %s, deleted %s", res["made"], res["deleted"])
        except Exception as exc:  # a backup problem must never take the server down
            log.warning("auto backup failed: %s", exc)
        await asyncio.sleep(3600)


async def _maint_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(send_maint_digest)
        except Exception as exc:  # a reminder problem must never take the server down
            log.warning("maintenance reminder failed: %s", exc)
        await asyncio.sleep(3600)


def _fault_logged(dev_id: str, rec: dict) -> None:
    """After a fault is written to a device's history: warn when the same code keeps coming back."""
    ev = notifier.load()["events"]
    if not rec.get("code"):
        return
    n = equip.repeat_count(dev_id, rec["code"], int(ev["repeat_days"]))
    if n == int(ev["repeat_n"]):  # alert once when the count is reached, not on every later repeat
        try:
            tag = equip.get(dev_id)["tag"]
        except KeyError:
            return
        notifier.fire("repeat", "【故障查询】同一故障反复出现", f"设备 {tag} 的故障 {rec['code']} 在 {ev['repeat_days']} 天内已记录 {n} 次，建议查找根本原因（接线、散热、负载、参数），不要只复位。")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Pick up PDFs copied into local/inbox while the server was down (in the background, never blocks start)."""
    if store.inbox_dir.is_dir() and any(p.suffix.lower() == ".pdf" for p in store.inbox_dir.iterdir()):
        task = asyncio.create_task(_scan_and_extract())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    loop_task = asyncio.create_task(_maint_loop())
    backup_task = asyncio.create_task(_backup_loop())
    try:
        yield
    finally:
        loop_task.cancel()
        backup_task.cancel()


app = FastAPI(title="Inverter Fault Assistant", docs_url=None, redoc_url=None, lifespan=_lifespan)






_PARAM_RE = re.compile(r"\[([^\]\[]{2,40})\]\s*([A-Za-z][A-Za-z0-9]{1,6})?")


def _catalog() -> list[dict]:
    try:
        return json.loads(data_file(settings.data_dir, "manuals_catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


_BARE_PARAM_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,5}[0-9]?-?)(?![A-Za-z0-9])")
_NOT_PARAMS = {
    "PLC", "EMC", "IGBT", "PTC", "CPU", "LED", "USB", "CAN", "PWM", "STO", "DC", "AC", "VDC", "RMS", "EEPROM", "RTC",
    "ATV", "IP", "IO", "DI", "AI", "AO", "DO", "PT", "NTC", "PID", "FDR", "MDL", "AFE", "BU", "LH", "PCBA", "CPLD",
    "TCP", "HMI", "LCD", "PC", "RS", "CRC", "SD", "VW", "NO", "NC", "IEC", "UL", "EN", "AWG", "GG",
}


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


def _site_search(codes: list[str], entries: list[dict], text: str, series_id: str | None, limit: int, params: list[str] | None = None) -> list[dict]:
    names = " ".join(e.get("name", "") for e in entries[:3])
    return store.search(
        codes, f"{text} {names}".strip(), series_id, limit,
        params=_fault_params(entries) if params is None else params, snippet_size=550 if settings.small_model else 800,
    )


# ------------------------------------------------------------ site title
DEFAULT_TITLE = "设备故障查询"
DEFAULT_SUBTITLE = "输入故障代码，或拍下面板照片，给出说明、原因和处理办法"


def _site_path() -> Path:
    return Path(settings.local_dir) / "site.json"


def _site() -> dict:
    """Title/subtitle shown on the query page: admin setting > SITE_TITLE in .env > built-in default."""
    data: dict = {}
    try:
        data = json.loads(_site_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    title = str(data.get("title") or settings.site_title or DEFAULT_TITLE).strip()[:40]
    sub = data.get("subtitle")
    sub = DEFAULT_SUBTITLE if sub is None else str(sub).strip()[:80]
    return {"title": title or DEFAULT_TITLE, "subtitle": sub, "drawings_download": bool(data.get("drawings_download"))}


# ------------------------------------------------- manual -> fault codes (any brand)
_extract_sem = asyncio.Semaphore(1)
MAX_LLM_PAGES = 120


class ExtractError(ValueError):
    pass


def _set_job(jid: str, message: str) -> None:
    if jid in importer.jobs.items:
        importer.jobs.items[jid]["message"] = message


async def _llm_extract(jid: str, pages: list[dict], wanted: list[int]) -> list[dict]:
    if not llm.enabled:
        raise ExtractError("没有配置大模型，请改用“规则提取”，或先在 .env 里配置大模型")
    sel = [p for p in pages if p["page"] in set(wanted)][:MAX_LLM_PAGES]
    found: dict[str, dict] = {}
    failed = 0
    for n, p in enumerate(sel, 1):
        _set_job(jid, f"大模型整理第 {p['page']} 页（{n}/{len(sel)}）…")
        try:
            raw = await llm.chat(LLM_SYSTEM, LLM_PROMPT.format(page=p["text"][:6000]), None, "image/jpeg", 2500)
            data = parse_json_object(raw)
            items = data.get("entries", []) if isinstance(data, dict) else []
            for it in verify_llm_entries(items if isinstance(items, list) else [], p["page"], p["text"]):
                key = norm(it["code"])
                old = found.get(key)
                if not old or len(it["cause"] + it["remedy"]) > len(old["cause"] + old["remedy"]):
                    found[key] = it
        except LLMError as exc:
            log.warning("llm extract failed on page %s: %s", p["page"], exc)
            failed += 1
    if sel and failed == len(sel):
        raise ExtractError("大模型调用全部失败，请检查大模型设置后重试")
    return list(found.values())


def _accept(cands: list[dict], series_override: str = "", brand_override: str = "") -> tuple[int, int, list[str], list[str]]:
    """Turn reviewed candidates into knowledge-base entries. Returns (added, skipped, errors, finished ids)."""
    existing = {(e["series"], norm(e["code"])) for e in store.list_entries()}
    added = skipped = 0
    errors: list[str] = []
    done: list[str] = []
    for c in cands:
        raw_series = (c.get("series") or series_override or "").strip()
        if not raw_series:
            errors.append(f"{c['code']}：没有填写系列")
            continue
        series_id = kb.canonical_series(raw_series)
        has_manual = any(e.series == series_id and e.origin == "manual" for e in kb.lookup(c["code"], series_id))
        if has_manual or (series_id, norm(c["code"])) in existing:
            skipped += 1
            done.append(c["id"])
            continue
        tag = "，低可信，请核对" if c.get("confidence") == "low" else ""
        brand = c.get("brand") or brand_override or kb.series.get(series_id, {}).get("brand") or guess_brand(series_id) or guess_brand(c.get("doc_title", ""))
        try:
            store.add_entry({
                "series": series_id,
                "brand": brand,
                "doc_id": c.get("doc_id", ""),
                "code": c["code"], "name": c.get("name", ""), "cause": c.get("cause", ""),
                "remedy": c.get("remedy", ""), "reset": c.get("reset", ""),
                "auto": True,
                "source": f"{c.get('doc_title') or '手册'} 第{c.get('page', '?')}页（自动提取{tag}）",
            })
        except StoreError as exc:
            errors.append(f"{c['code']}：{exc}")
            continue
        existing.add((series_id, norm(c["code"])))
        added += 1
        done.append(c["id"])
    if added:
        kb.set_local(store.entry_objects())
    return added, skipped, errors, done


async def _run_extract(jid: str, doc_id: str, mode: str, brand: str, series: str, page_from: int | None, page_to: int | None, auto_accept: bool) -> None:
    async with _extract_sem:
        try:
            doc = store.get_doc(doc_id)
            pages = await run_in_threadpool(store.doc_pages, doc_id)
            if not pages:
                raise ExtractError("这份资料没有可检索的文字（扫描版或图片 PDF），无法自动提取")
            fname = next((f["orig"] for f in doc["files"] if f["type"] == "pdf"), doc["title"])
            det_brand, det_series = await run_in_threadpool(detect_brand_series, fname, pages)
            brand = (brand or det_brand).strip()
            series_id = kb.canonical_series(series) if series.strip() else (doc.get("series") or det_series)
            _set_job(jid, "查找故障码表所在的页…")
            style, wanted = await run_in_threadpool(locate_pages, pages, page_from, page_to)
            if not wanted:
                raise ExtractError("没有在这份手册里找到故障码表。可以在“提取故障码”里手动填写故障码表所在的页码范围再试")
            items: list[dict] = []
            if mode in ("rule", "auto"):
                _set_job(jid, f"按规则提取（{len(wanted)} 页）…")
                items = await run_in_threadpool(parse_rules, pages, style, wanted)
            if mode == "llm" or (mode == "auto" and llm.enabled and len(items) < 3):
                items = await _llm_extract(jid, pages, wanted)
            if not items:
                raise ExtractError("找到了疑似故障码表的页，但没有切分出条目。可以改用“大模型提取”，或缩小页码范围再试")
            for it in items:
                it.setdefault("warn", quality_warnings(it))
            ocr_pages = {p["page"] for p in pages if p.get("ocr")}
            for it in items:
                if it.get("page") in ocr_pages:
                    it["warn"] = [*it.get("warn", []), "这一页是 OCR 识别的，请对照原页图片核对"]
                    if it.get("confidence") == "high":
                        it["confidence"] = "medium"
            meta = {"brand": brand, "series": series_id, "doc_title": doc["title"]}
            new = candidates.replace_for_doc(doc_id, items, meta)
            if series_id and not doc.get("series"):
                await run_in_threadpool(store.update_doc, doc_id, doc["title"], doc["kind"], series_id, doc.get("codes", []), doc.get("text", ""))
            low = sum(1 for c in new if c["confidence"] == "low")
            if auto_accept and series_id:
                added, skipped, errors, done = await run_in_threadpool(_accept, new)
                candidates.pop(ids=done)
                importer.jobs.done(jid, True, f"已自动启用 {added} 条，跳过 {skipped} 条（手册里已有或重复），{len(errors)} 条失败")
            else:
                hint = "" if series_id else "；没有识别出系列，采用时请填写系列"
                importer.jobs.done(jid, True, f"提取到 {len(new)} 条（{low} 条可信度低），请到“待审核”里检查后采用{hint}")
        except Exception as exc:  # noqa: BLE001
            log.warning("extract failed: %s", exc)
            importer.jobs.done(jid, False, str(exc) if isinstance(exc, (ExtractError, LLMError, ValueError)) else "提取失败：" + exc.__class__.__name__)


def _start_extract(doc_id: str, mode: str = "auto", brand: str = "", series: str = "", page_from: int | None = None,
                   page_to: int | None = None, auto_accept: bool = False) -> str:
    title = store.get_doc(doc_id)["title"]
    jid = importer.jobs.start(f"提取故障码：{title}")
    task = asyncio.create_task(_run_extract(jid, doc_id, mode, brand, series, page_from, page_to, auto_accept))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return jid


_ocr_sem = asyncio.Semaphore(1)  # OCR is CPU heavy: one document at a time


async def _run_ocr(jid: str, doc_id: str, then_extract: bool) -> None:
    """Read the text of scanned PDF pages (and of photographed pages when no vision model is set) with OCR."""
    async with _ocr_sem:
        try:
            doc = store.get_doc(doc_id)
            blank = await run_in_threadpool(store.blank_pages, doc_id)
            todo: dict[str, list[int]] = {}
            for name, page in blank:
                todo.setdefault(name, []).append(page)
            total = sum(len(v) for v in todo.values())
            cap = settings.ocr_max_pages
            done_n = failed = 0
            for name, pages_ in todo.items():
                data = (await run_in_threadpool(store.file_path, doc_id, name))[0].read_bytes()
                got: dict[int, str] = {}
                for page in pages_:
                    if done_n >= cap:
                        break
                    try:
                        got[page] = await asyncio.to_thread(ocr.ocr_pdf_page, data, page - 1)
                    except Exception as exc:  # noqa: BLE001
                        failed += 1
                        log.warning("ocr page %s of %s failed: %s", page, name, exc)
                    done_n += 1
                    if done_n % 10 == 0 and got:
                        await run_in_threadpool(store.set_ocr_pages, doc_id, name, got)  # searchable while it runs
                        got = {}
                    _set_job(jid, f"OCR 识别中 {done_n}/{min(total, cap)} 页…")
                if got:
                    await run_in_threadpool(store.set_ocr_pages, doc_id, name, got)
            imgs = 0
            if not llm.can_see:
                for f in doc["files"]:
                    if f["type"] == "image" and not f.get("has_summary"):
                        path, _ = await run_in_threadpool(store.file_path, doc_id, f["name"])
                        try:
                            text = await asyncio.to_thread(ocr.ocr_bytes, path.read_bytes())
                        except Exception as exc:  # noqa: BLE001
                            log.warning("ocr image failed: %s", exc)
                            continue
                        if len(text) >= 10:
                            await run_in_threadpool(store.set_file_summary, doc_id, f["name"], text)
                            imgs += 1
            if todo and failed >= max(1, done_n // 2):
                raise ExtractError(f"OCR 失败太多（{failed}/{done_n} 页），请检查服务器的 OCR 安装")
            msg = f"OCR 完成：识别 {done_n - failed} 页" + (f"，图片 {imgs} 张" if imgs else "") + (f"，{failed} 页失败" if failed else "")
            if total > cap:
                msg += f"（共 {total} 页，按设置只读前 {cap} 页）"
            started = then_extract and _maybe_auto_extract(doc_id)
            importer.jobs.done(jid, True, msg + ("，已开始查找故障码表" if started else "") + "。OCR 文字难免有错，请抽查。")
        except Exception as exc:  # noqa: BLE001
            log.warning("ocr job failed: %s", exc)
            importer.jobs.done(jid, False, str(exc) if isinstance(exc, (ExtractError, KeyError, StoreError)) else "OCR 失败：" + exc.__class__.__name__)


def _start_ocr(doc_id: str, then_extract: bool = True) -> str:
    title = store.get_doc(doc_id)["title"]
    jid = importer.jobs.start(f"OCR 识别：{title}")
    task = asyncio.create_task(_run_ocr(jid, doc_id, then_extract))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return jid


def _maybe_auto_extract(doc_id: str) -> str | None:
    """After a manual is uploaded/scanned: look for its fault table (results wait for review)."""
    if not settings.auto_extract:
        return None
    try:
        d = store.get_doc(doc_id)
    except KeyError:
        return None
    if d["kind"] != "manual" or not any(f["type"] == "pdf" and not f.get("scanned") for f in d["files"]):
        return None
    return _start_extract(doc_id, auto_accept=settings.auto_accept_extract)


async def _scan_and_extract() -> list[dict]:
    results = await run_in_threadpool(store.scan_inbox, kb.resolve_series, _catalog())
    for r in results:
        if r.get("ok") and r.get("doc_id"):
            _maybe_auto_extract(r["doc_id"])
    return results


# ---------------------------------------------------------------- rate limit
_hits: dict[str, deque[float]] = defaultdict(deque)
_admin_fail: dict[str, deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    if settings.trust_proxy:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate(request: Request) -> None:
    limit = settings.rate_limit_per_min
    if limit <= 0:
        return
    ip, now = _client_ip(request), time.monotonic()
    if len(_hits) > 2000:  # forget addresses that have not asked for a minute, so the table cannot grow forever
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > 60]:
            del _hits[k]
    q = _hits[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "请求太频繁，请稍后再试")
    q.append(now)


# --------------------------------------------------------------------- image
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


# ------------------------------------------------------------------ answers


def _build_prompt(codes: list[str], entries: list[dict], notes: list[dict], note: str, image_reading: dict | None, fams: list[dict] | None = None) -> str:
    ref = json.dumps(
        [
            {k: e[k] for k in ("series", "code", "name", "cause", "remedy", "reset_label", "origin")}
            for e in entries
        ],
        ensure_ascii=False,
        indent=1,
    )
    parts = [
        f"用户查询的故障代码：{', '.join(codes) if codes else '（未识别到）'}",
        f"<reference>\n{ref}\n</reference>",
    ]
    if notes:
        site = json.dumps(
            [{"title": n["title"], "type": n["kind_label"], "series": n["series"], "page": n["page"], "content": n["snippet"]} for n in notes],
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


# ----------------------------------------------------------------------- API
@app.get("/api/health")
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
    }


@app.get("/api/site")
def site() -> dict:
    return _site()


@app.get("/api/series")
def series() -> JSONResponse:
    return JSONResponse(kb.series_list(), headers={"Cache-Control": "no-store"})


@app.get("/api/docs/{doc_id}/files/{name}")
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


@app.get("/api/flows")
def flows_list(q: str = "", category: str = "", group: str = "") -> list[dict]:
    """Troubleshooting flows by symptom: with q the best matches first, without q all of them (optionally one menu group)."""
    return flows.search(q.strip()[:200], category.strip()[:20], 300 if not q.strip() else 8, group.strip()[:20])


@app.get("/api/flows/groups")
def flows_groups() -> list[dict]:
    """The menu: which groups there are and how many flows each holds."""
    return flows.groups()


@app.get("/api/flows/{flow_id}")
def flows_get(flow_id: str) -> dict:
    try:
        return flows.get(flow_id)
    except KeyError:
        raise HTTPException(404, "没有这个排查流程")


class FlowFeedback(BaseModel):
    node: str = ""
    helped: bool = True


@app.post("/api/flows/{flow_id}/feedback")
def flows_feedback(flow_id: str, body: FlowFeedback, request: Request) -> dict:
    """Did the conclusion solve it? Only counted, never shown with a name; the admin sees which flows work."""
    _check_rate(request)
    try:
        flows.get(flow_id)
    except KeyError:
        raise HTTPException(404, "没有这个排查流程")
    events.add("flow", flow_id, body.node[:20], "", body.helped)
    return {"ok": True}


@app.post("/api/plan")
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


@app.post("/api/diagnose")
async def diagnose(
    request: Request,
    code: str = Form(""),
    series: str = Form(""),
    note: str = Form(""),
    equipment: str = Form(""),
    image: UploadFile | None = File(None),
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

    codes, approx = kb.extract_codes(code)

    # --- read the photo -------------------------------------------------
    if img_bytes:
        if not llm.can_see:
            if ocr.status()["images"]:
                try:
                    text = await asyncio.to_thread(ocr.ocr_bytes, img_bytes)
                except Exception as exc:
                    log.warning("photo OCR failed: %s", exc)
                    text = ""
                found, near = kb.extract_codes(text)
                got_any = bool(found or near)
                codes += [c for c in found if c not in codes]
                approx += [c for c in near if c not in approx and c not in codes]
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
                found, near = kb.extract_codes(" ".join(str(c) for c in image_reading.get("codes", [])))
                codes += [c for c in found if c not in codes]
                approx += [c for c in near if c not in approx and c not in codes]
                if not series_id:
                    series_id = kb.resolve_series(str(image_reading.get("brand_series", "")))

    use_codes = codes or approx
    entries: list = []
    for c in use_codes:
        entries += kb.lookup(c, series_id)
    if not entries and note:
        entries = kb.search_text(note, series_id)
    seen, unique = set(), []
    for e in entries:
        key = (e.series, e.code, e.id)
        if key not in seen:
            seen.add(key)
            unique.append(e)
    unique.sort(key=lambda e: (e.origin != "case", -e.hits if e.origin == "case" else 0))  # repair results from this plant come first
    entry_dicts = [e.to_dict() for e in unique[: 4 if settings.small_model else 12]]

    if series_id and entry_dicts and all(e["series"] != series_id for e in entry_dicts):
        warnings.append(f"所选系列 {series_id} 中没有该代码，已显示其他系列的同名条目。")

    # --- site knowledge (admin-entered notes, drawings, PDF manual pages) ---
    query_text = " ".join(x for x in [code, note, (image_reading or {}).get("description", "")] if x)
    site_notes = await run_in_threadpool(_site_search, use_codes, entry_dicts, query_text, series_id, 3 if settings.small_model else 5)
    fams = expert.classify(use_codes, entry_dicts, " ".join(x for x in [note, (image_reading or {}).get("description", "")] if x), 1 if settings.small_model else 2)

    # --- compose the answer --------------------------------------------
    mode = "kb"
    answer = ""
    if llm.enabled and (entry_dicts or site_notes or use_codes or fams):
        try:
            prompt = _build_prompt(use_codes, entry_dicts, site_notes, note, image_reading, fams)
            answer = await llm.chat(SMALL_SYSTEM_PROMPT if settings.small_model else SYSTEM_PROMPT, prompt)
            mode = "kb+llm" if (entry_dicts or site_notes) else "llm-only"
        except LLMError as exc:
            log.warning("answer generation failed: %s", exc)
            warnings.append("大模型暂时不可用，已显示库中原文条目。")
    if not answer:
        if entry_dicts or site_notes or fams:
            answer = plain_answer(entry_dicts, bool(approx and not codes), site_notes, fams, llm.enabled)
        else:
            mode = "none"
            answer = "库中没有找到对应条目。请核对面板上的代码（注意大小写和数字 1 与字母 l），并选择正确的设备系列。"

    missed = usage.record(use_codes or ([code.strip()] if code.strip() else []), series_id or "", note if not use_codes else "", mode != "none")
    if missed and missed == int(notifier.load()["events"]["misses_threshold"]):
        notifier.fire("misses", "【故障查询】有一条查询反复没查到", f"“{(use_codes or [code or note])[0]}”（系列 {series_id or '未选'}）已被查了 {missed} 次但库里没有结果，请到管理页“故障条目 → 没查到的代码”补充。")
    events.add("query", (use_codes or [code])[0] if (use_codes or code) else "", series_id or "", device["tag"] if device else "", mode != "none")
    device_info = None
    if device:
        device_info = {"id": device["id"], "tag": device["tag"], "name": device["name"], "location": device["location"],
                       "recent": [{"ts": r["ts"], "code": r["code"], "cause": r["cause"], "remedy": r["remedy"], "reporter": r["reporter"]}
                                  for r in routes_equipment.recent_visible(equip, store, device["id"], 5)]}
    flow_hits = flows.search(" ".join(x for x in [note, (image_reading or {}).get("description", "")] if x), "", 3) if (note.strip() or image_reading) else []
    return JSONResponse(
        {
            "mode": mode,
            "flows": flow_hits,
            "codes": use_codes,
            "approximate": bool(approx and not codes),
            "series": series_id,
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


MAX_PENDING_CASES = 200


class CaseIn(BaseModel):
    series: str
    code: str
    cause: str = ""
    remedy: str = ""
    reporter: str = ""
    equipment: str = ""  # id of the device it happened on (optional): also goes into that device's fault history


@app.post("/api/cases")
def record_case(body: CaseIn, request: Request) -> dict:
    """Maintenance staff record what the fault really was and what fixed it (shown first on later queries)."""
    if not settings.cases_enabled:
        raise HTTPException(403, "管理员关闭了现场案例记录")
    _check_rate(request)
    if settings.case_review and sum(1 for e in store.list_entries() if e.get("pending")) >= MAX_PENDING_CASES:
        raise HTTPException(429, "待审核的案例太多了，请先通知管理员处理")
    if len(body.cause.strip()) < 2 and len(body.remedy.strip()) < 2:
        raise HTTPException(400, "请写一下实际原因或处理办法")
    series_id = kb.canonical_series(body.series) if body.series.strip() else ""
    known = kb.lookup(body.code, series_id or None)
    name = next((e.name for e in known if e.name), "") or "现场案例"
    try:
        entry, new = store.add_case({"series": series_id, "code": body.code, "name": name, "cause": body.cause, "remedy": body.remedy, "reporter": body.reporter}, review=settings.case_review)
    except StoreError as exc:
        raise _bad(exc)
    _refresh_entries()
    if body.equipment.strip():
        try:
            row = equip.log_add(body.equipment.strip(), {"code": entry["code"], "cause": entry["cause"], "remedy": entry["remedy"], "reporter": entry.get("reporter", ""), "case_id": entry["id"]})
            _fault_logged(body.equipment.strip(), row)
        except (KeyError, ValueError):
            pass  # an unknown device never blocks recording the case itself
    try:
        dev_tag = equip.get(body.equipment.strip())["tag"] if body.equipment.strip() else ""
    except KeyError:
        dev_tag = ""
    events.add("case", entry["code"], entry["series"], dev_tag)
    if entry.get("pending") and new:
        notifier.fire("new_case", "【故障查询】有新的现场案例待审核", f"{entry['series']} {entry['code']}（{dev_tag or '未选设备'}，{entry.get('reporter') or '匿名'}）\n原因：{entry['cause'][:120]}\n处理：{entry['remedy'][:120]}\n请到管理页“故障条目”审核。")
    audit.add(entry.get("reporter") or "现场", "public", _client_ip(request), "POST /cases", f"{'记录' if new else '确认'}案例 {entry['series']} {entry['code']}：{entry['cause'][:60]}")
    return {"ok": True, "new": new, "id": entry["id"], "hits": entry["hits"], "pending": bool(entry.get("pending"))}


@app.post("/api/cases/{entry_id}/confirm")
def confirm_case(entry_id: str, request: Request) -> dict:
    """'我也是这个原因': one more person saw the same cause."""
    if not settings.cases_enabled:
        raise HTTPException(403, "管理员关闭了现场案例记录")
    _check_rate(request)
    try:
        e = store.confirm_case(entry_id)
    except KeyError:
        raise HTTPException(404, "案例不存在")
    _refresh_entries()
    audit.add("现场", "public", _client_ip(request), "POST /cases/confirm", f"确认案例 {e['series']} {e['code']}")
    return {"ok": True, "hits": e["hits"]}


# --------------------------------------------------------------------- admin
def require_admin(request: Request) -> None:
    """Admin API is off unless a token or an account exists; the token is sent as a Bearer / X-Admin-Token header.

    ADMIN_TOKEN(S) may do everything, VIEW_TOKEN only reads, and accounts made in the admin page have the permissions
    that were ticked for them. request.state.who / .role / .perms tell the handlers and the audit log who is calling.
    """
    if not settings.tokens and not accounts.count():
        raise HTTPException(503, "管理功能未启用：程序没有读到 ADMIN_TOKEN。请看下方的检查提示")
    ip, now = _client_ip(request), time.monotonic()
    fails = _admin_fail[ip]
    while fails and now - fails[0] > 300:
        fails.popleft()
    if len(fails) >= 10:
        raise HTTPException(429, "令牌错误次数过多，请 5 分钟后再试")
    auth = request.headers.get("authorization", "")
    given = auth[7:] if auth.lower().startswith("bearer ") else request.headers.get("x-admin-token", "")
    hit = None
    for name, token, role in settings.tokens:  # compare against every token so timing does not tell which one matched
        if hmac.compare_digest(given.encode(), token.encode()) and hit is None:
            hit = (name, role, {"*"} if role == "admin" else set())
    if hit is None:
        acct = accounts.verify(given)
        if acct is None:
            fails.append(now)
            raise HTTPException(401, "管理令牌不正确")
        if not acct["enabled"]:
            raise HTTPException(401, "这个账户已被停用，请联系管理员")
        hit = (acct["name"], "member", set(acct["perms"]))
    request.state.who, request.state.role, request.state.perms = hit
    path = request.url.path[len("/api/admin"):]
    is_case = False
    if path.startswith("/entries/") and request.method in ("PUT", "DELETE"):
        try:
            is_case = bool(store.get_entry(path.split("/")[2]).get("case"))
        except (KeyError, IndexError):
            pass
    need = required(request.method, path, is_case)
    if not allowed(hit[2], need):
        raise HTTPException(403, missing_text(need))


def _note(request: Request, text: str) -> None:
    """What the audit log should say about this request (set by the handler)."""
    request.state.audit_detail = text


@app.middleware("http")
async def _audit_admin_changes(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/admin/") and request.method not in ("GET", "HEAD", "OPTIONS") and hasattr(request.state, "who"):
        audit.add(
            request.state.who,
            request.state.role,
            _client_ip(request),
            f"{request.method} {path[len('/api/admin'):]}",
            getattr(request.state, "audit_detail", ""),
            response.status_code,
        )
    return response


_tasks: set = set()
admin = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


class EntryIn(BaseModel):
    series: str
    code: str
    name: str = ""
    cause: str = ""
    remedy: str = ""
    reset: str = ""
    brand: str | None = None  # None = keep what is stored (edit) / guess from the model name (new)


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(400, str(exc))


def _refresh_entries() -> None:
    kb.set_local(store.entry_objects())


@admin.get("/ping")
def admin_ping(request: Request) -> dict:
    return {
        "ok": True,
        "who": request.state.who,
        "role": request.state.role,
        "perms": sorted(request.state.perms),
        "undo": snaps.list()[:1],
        "stats": store.stats(),
        "llm_vision": llm.can_see,
        "ocr": ocr.status(),
        "kinds": KINDS,
        "reset_labels": {k: v for k, v in RESET_LABELS.items() if k},
        "series": [s["id"] for s in kb.series_list()],
        "max_upload_mb": settings.max_upload_mb,
    }


@admin.post("/docs/{doc_id}/ocr")
def admin_ocr(doc_id: str) -> dict:
    """Read the text of the scanned pages of this document with OCR (background job)."""
    try:
        store.get_doc(doc_id)
    except KeyError:
        raise HTTPException(404, "资料不存在")
    st = ocr.status()
    if not st["engine"]:
        raise HTTPException(400, "服务器没有安装 OCR：请安装 tesseract-ocr（含 chi_sim 中文数据）或 pip 安装 rapidocr-onnxruntime，详见 README。")
    if not st["pdf"]:
        raise HTTPException(400, "服务器缺少 pypdfium2，无法把 PDF 页转成图片：pip install pypdfium2")
    if not store.blank_pages(doc_id) and not any(f["type"] == "image" for f in store.get_doc(doc_id)["files"]):
        raise HTTPException(400, "这份资料里没有需要识别的扫描页")
    return {"job": _start_ocr(doc_id, then_extract=True)}


@admin.get("/docs/{doc_id}/page/{page}")
def admin_doc_page(doc_id: str, page: int) -> dict:
    """The text the program read from one page of a manual (to check an extracted entry against its source)."""
    info = store.page_info(doc_id, page)
    if not info:
        raise HTTPException(404, "没有这一页")
    pdf = info["file"].lower().endswith(".pdf")
    url = f"/api/docs/{doc_id}/files/{info['file']}" if info["file"] else ""
    return {**info, "pdf": pdf, "url": url, "image": pdf and ocr.can_render()}


@admin.get("/docs/{doc_id}/page/{page}/image")
async def admin_doc_page_image(doc_id: str, page: int) -> Response:
    """The page as a picture (PDF only), rendered on demand."""
    info = store.page_info(doc_id, page)
    if not info or not info["file"].lower().endswith(".pdf"):
        raise HTTPException(404, "没有这一页的图片")
    if not ocr.can_render():
        raise HTTPException(404, "服务器缺少 pypdfium2，无法显示页面图片")
    path, _ = store.file_path(doc_id, info["file"])

    def render() -> bytes:
        buf = io.BytesIO()
        ocr.render_page(path.read_bytes(), page - 1, 1.6).convert("RGB").save(buf, format="JPEG", quality=82)
        return buf.getvalue()

    try:
        data = await asyncio.to_thread(render)
    except Exception as exc:  # noqa: BLE001
        log.warning("page render failed: %s", exc)
        raise HTTPException(404, "这一页无法显示为图片")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


@admin.get("/entries")
def admin_entries() -> list[dict]:
    return store.list_entries()


@admin.post("/entries")
def admin_add_entry(body: EntryIn, request: Request) -> dict:
    data = body.model_dump(exclude_none=True)
    data["series"] = kb.canonical_series(data["series"]) if data["series"].strip() else ""
    try:
        entry = store.add_entry(data)
    except StoreError as exc:
        raise _bad(exc)
    _refresh_entries()
    _note(request, f"新增 {entry['series']} {entry['code']}")
    return entry


@admin.put("/entries/{entry_id}")
def admin_update_entry(entry_id: str, body: EntryIn, request: Request) -> dict:
    data = body.model_dump(exclude_none=True)
    data["series"] = kb.canonical_series(data["series"]) if data["series"].strip() else ""
    try:
        entry = store.update_entry(entry_id, data)
    except StoreError as exc:
        raise _bad(exc)
    except KeyError:
        raise HTTPException(404, "条目不存在")
    _refresh_entries()
    _note(request, f"修改 {entry['series']} {entry['code']}")
    return entry


@admin.delete("/entries/{entry_id}")
def admin_delete_entry(entry_id: str, request: Request) -> dict:
    try:
        old = store.get_entry(entry_id)
        store.delete_entry(entry_id)
    except KeyError:
        raise HTTPException(404, "条目不存在")
    snaps.save("删除词条", request.state.who, [old], [])
    _refresh_entries()
    _note(request, f"删除 {old['series']} {old['code']} {old.get('name', '')[:40]}")
    return {"ok": True}


def _clear_extracted(doc_id: str, doc_title: str, request: Request) -> dict:
    """Throw away everything the program extracted from one manual: pending candidates and adopted entries."""
    cands = candidates.pop(doc_id=doc_id)
    ents = store.pop_auto_entries(doc_id, doc_title)
    if ents:
        _refresh_entries()
    snaps.save(f"清除《{doc_title}》提取结果", request.state.who, ents, cands)
    _note(request, f"清除《{doc_title}》：词条 {len(ents)}，待审核 {len(cands)}")
    return {"candidates": len(cands), "entries": len(ents), "undo": bool(ents or cands)}


@admin.post("/docs/{doc_id}/clear-extracted")
def admin_clear_extracted(doc_id: str, request: Request) -> dict:
    """Start over for one manual: remove its pending candidates and the entries adopted from it."""
    try:
        title = store.get_doc(doc_id)["title"]
    except KeyError:
        raise HTTPException(404, "资料不存在")
    return _clear_extracted(doc_id, title, request)


@admin.post("/entries/purge-auto")
def admin_purge_auto_entries(request: Request) -> dict:
    """Remove every entry extracted from a manual (typed-in entries stay)."""
    gone = store.pop_auto_entries()
    if gone:
        _refresh_entries()
    snaps.save("清除全部自动提取词条", request.state.who, gone, [])
    _note(request, f"清除全部自动提取词条 {len(gone)} 条")
    return {"entries": len(gone), "undo": bool(gone)}


def _knowledge_endpoints(name: str, label: str, obj, validate):
    """GET/PUT/DELETE for one editable knowledge file (plan templates, troubleshooting families)."""

    def get() -> dict:
        path = obj.source_path()
        return {"text": path.read_text(encoding="utf-8"), "custom": bool(obj.override and obj.override.is_file())}

    def put(body: TextIn, request: Request) -> dict:
        try:
            doc = json.loads(body.text)
        except ValueError as exc:
            raise HTTPException(400, f"不是有效的 JSON：{exc}")
        errs = validate(doc)
        if errs:
            raise HTTPException(400, "；".join(errs[:6]))
        obj.override.parent.mkdir(parents=True, exist_ok=True)
        tmp = obj.override.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, obj.override)
        obj.reload()
        _note(request, f"修改{label}")
        return {"ok": True}

    def delete(request: Request) -> dict:
        if obj.override and obj.override.is_file():
            obj.override.unlink()
        obj.reload()
        _note(request, f"{label}恢复为程序自带版本")
        return {"ok": True}

    admin.get(f"/{name}")(get)
    admin.put(f"/{name}")(put)
    admin.delete(f"/{name}")(delete)


class TextIn(BaseModel):
    text: str


_knowledge_endpoints("plans", "改造方案模板", plans, plans_validate)


def _plans_doc() -> dict:
    return json.loads(plans.source_path().read_text(encoding="utf-8"))


@admin.get("/plans/text")
def admin_plans_text() -> dict:
    """The plan templates as plain editable text (the JSON endpoints above stay for tools that want JSON)."""
    return {"text": plans_text.render(_plans_doc()), "custom": bool(plans.override and plans.override.is_file()), "skeleton": plans_text.SKELETON}


@admin.post("/plans/check")
def admin_plans_check(body: TextIn) -> dict:
    doc, errors, warnings = plans_text.parse(body.text)
    if doc is None:
        return {"ok": False, "errors": errors, "warnings": warnings, "plans": []}
    allp = doc["plans"] + ([doc["generic"]] if "generic" in doc else [])
    return {"ok": True, "errors": [], "warnings": warnings,
            "plans": [{"title": p["title"], "sections": len(p["sections"]), "items": sum(len(x["items"]) for x in p["sections"]), "keywords": len(p["keywords"])} for p in allp]}


@admin.put("/plans/text")
def admin_plans_save_text(body: TextIn, request: Request) -> dict:
    doc, errors, warnings = plans_text.parse(body.text)
    if doc is None:
        raise HTTPException(400, "；".join(errors))
    plans.override.parent.mkdir(parents=True, exist_ok=True)
    tmp = plans.override.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, plans.override)
    plans.reload()
    _note(request, f"修改改造方案模板（共 {len(plans.plans)} 个方案）")
    return {"ok": True, "plans": len(plans.plans), "warnings": warnings}
_knowledge_endpoints("expert", "排查经验库", expert, expert_validate)


def _expert_doc() -> dict:
    doc = json.loads(expert.source_path().read_text(encoding="utf-8"))
    doc.pop("_note", None)
    return doc


@admin.get("/expert/text")
def admin_expert_text() -> dict:
    """The troubleshooting knowledge as plain editable text (the JSON endpoint above stays for tools)."""
    return {"text": expert_text.render(_expert_doc()), "custom": bool(expert.override and expert.override.is_file()), "skeleton": expert_text.SKELETON}


@admin.post("/expert/check")
def admin_expert_check(body: TextIn) -> dict:
    doc, errors, warnings = expert_text.parse(body.text)
    if doc is None:
        return {"ok": False, "errors": errors, "warnings": warnings, "families": []}
    return {"ok": True, "errors": [], "warnings": warnings, "symptoms": len(doc["symptoms"]),
            "families": [{"title": f["title"], "causes": len(f["causes"]), "steps": len(f["steps"]), "field": len(f["field"])} for f in doc["families"]]}


@admin.put("/expert/text")
def admin_expert_save_text(body: TextIn, request: Request) -> dict:
    doc, errors, warnings = expert_text.parse(body.text)
    if doc is None:
        raise HTTPException(400, "；".join(errors))
    expert.override.parent.mkdir(parents=True, exist_ok=True)
    tmp = expert.override.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, expert.override)
    expert.reload()
    _note(request, f"修改排查经验库（共 {len(expert.families)} 个故障类别）")
    return {"ok": True, "families": len(expert.families), "warnings": warnings}


CSV_COLUMNS = [("series", "系列"), ("brand", "品牌"), ("code", "故障代码"), ("name", "故障名称"), ("cause", "可能原因"), ("remedy", "处理办法"), ("reset", "复位方式")]
_CSV_ALIASES = {"series": ("系列", "型号", "series"), "brand": ("品牌", "brand"), "code": ("故障代码", "代码", "故障码", "code"), "name": ("故障名称", "名称", "故障", "name"),
                "cause": ("可能原因", "原因", "cause"), "remedy": ("处理办法", "处理方法", "解决办法", "措施", "remedy"), "reset": ("复位方式", "复位", "reset")}


@admin.get("/entries.csv")
def admin_entries_csv(auto: bool = False) -> Response:
    """The plant's own entries as a spreadsheet (UTF-8 with BOM so Excel shows the Chinese correctly). Extracted entries only with auto=1."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in CSV_COLUMNS])
    for e in store.list_entries():
        if e.get("pending") or (e.get("auto") and not auto):
            continue
        w.writerow([e.get(k, "") for k, _ in CSV_COLUMNS])
    data = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(data, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="fault-entries.csv"'})


@admin.post("/entries/import-csv")
async def admin_import_csv(request: Request, file: UploadFile = File(...)) -> dict:
    """Add entries from a spreadsheet saved as CSV. Rows that are already there (same series, code and cause) are skipped."""
    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "CSV 文件太大（最多 5 MB）")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise HTTPException(400, "无法识别文件编码，请在 Excel 里另存为 CSV UTF-8")
    rows = list(csv.reader(io.StringIO(text)))
    if len(rows) < 2:
        raise HTTPException(400, "文件里没有数据行")
    head = [h.strip().lower() for h in rows[0]]
    col = {}
    for key, names in _CSV_ALIASES.items():
        for i, h in enumerate(head):
            if h in names:
                col[key] = i
                break
    if "series" not in col or "code" not in col:
        raise HTTPException(400, "第一行表头里需要有“系列”和“故障代码”两列（其他列：品牌、故障名称、可能原因、处理办法、复位方式）")
    if len(rows) > 5001:
        raise HTTPException(400, "一次最多导入 5000 行")
    have = {(norm(e["series"]), norm(e["code"]), norm(e.get("cause", ""))) for e in store.list_entries()}
    series_seen: dict[str, str] = {}
    added = skipped = 0
    errors: list[str] = []
    for lineno, row in enumerate(rows[1:], 2):
        if not any(c.strip() for c in row):
            continue
        d = {k: (row[i].strip() if i < len(row) else "") for k, i in col.items()}
        if not d.get("series") or not d.get("code"):
            errors.append(f"第 {lineno} 行缺少系列或故障代码")
            continue
        n = norm(d["series"])
        d["series"] = series_seen.get(n) or kb.canonical_series(d["series"])
        series_seen[n] = d["series"]
        if d.get("reset") not in RESET_LABELS:
            d["reset"] = ""
        key = (norm(d["series"]), norm(d["code"]), norm(d.get("cause", "")))
        if key in have:
            skipped += 1
            continue
        try:
            store.add_entry({**d, "source": "CSV 导入"})
        except StoreError as exc:
            errors.append(f"第 {lineno} 行：{exc}")
            continue
        have.add(key)
        added += 1
    if added:
        _refresh_entries()
    _note(request, f"CSV 导入 {file.filename}：新增 {added}，跳过重复 {skipped}，出错 {len(errors)}")
    return {"added": added, "skipped": skipped, "errors": errors[:10], "error_count": len(errors)}


@admin.post("/entries/{entry_id}/approve")
def admin_approve_case(entry_id: str, request: Request) -> dict:
    """Let a recorded case show up in queries (edit it first with the normal edit button if needed)."""
    try:
        e = store.approve_case(entry_id)
    except KeyError:
        raise HTTPException(404, "案例不存在")
    _refresh_entries()
    _note(request, f"通过案例 {e['series']} {e['code']}")
    return {"ok": True}


class SeriesMerge(BaseModel):
    src: str
    dst: str


class SeriesBrand(BaseModel):
    series: str
    brand: str = ""


@admin.get("/series")
def admin_series() -> list[dict]:
    """Series with how many local entries each has (only local ones can be merged or re-branded)."""
    local: dict[str, int] = {}
    for e in store.list_entries():
        local[e["series"]] = local.get(e["series"], 0) + 1
    out = []
    for s in kb.series_list():
        out.append({"id": s["id"], "brand": s.get("brand", ""), "category": s.get("category", ""), "total": s["count"], "local": local.get(s["id"], 0), "from_file": not str(s.get("source", "")).startswith("现场录入")})
    return sorted(out, key=lambda x: (x["brand"] or "~", x["id"]))


@admin.post("/series/merge")
def admin_series_merge(body: SeriesMerge, request: Request) -> dict:
    """Move the local entries/documents of one series into another (the manual files in data/ are not touched)."""
    src, dst = body.src.strip(), kb.canonical_series(body.dst)
    if not src or not dst or src == dst:
        raise HTTPException(400, "请选择两个不同的系列")
    res = store.rename_series(src, dst)
    equip.rename_series(src, dst)
    cands = candidates.rename_series(src, dst)
    if not (res["entries"] or res["docs"] or cands):
        raise HTTPException(400, f"{src} 下没有可合并的本厂条目（来自手册文件 data/*.psv 的系列不能在这里改名）")
    _refresh_entries()
    _note(request, f"合并系列 {src} → {dst}：条目 {res['entries']}，资料 {res['docs']}，待审核 {cands}")
    return {**res, "candidates": cands, "dst": dst}


class SeriesCategory(BaseModel):
    series: str
    category: str


@admin.post("/series/category")
def admin_series_category(body: SeriesCategory, request: Request) -> dict:
    """Which kind of equipment a series is (drive, PLC, sensor...). Works for manual files too: it is a label, not an edit of the entries."""
    sid = kb.resolve_series(body.series.strip())
    if not sid:
        raise HTTPException(404, "没有这个系列")
    if body.category not in CATEGORIES:
        raise HTTPException(400, "设备类型只能是：" + "、".join(CATEGORIES))
    meta = _load_series_meta()
    meta[sid] = body.category
    _SERIES_META.parent.mkdir(parents=True, exist_ok=True)
    tmp = _SERIES_META.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_SERIES_META)
    kb.set_categories(meta)
    _note(request, f"{sid} 设备类型改为「{body.category}」")
    return {"series": sid, "category": body.category}


@admin.post("/series/brand")
def admin_series_brand(body: SeriesBrand, request: Request) -> dict:
    n = store.set_brand(body.series.strip(), body.brand.strip())
    if not n:
        raise HTTPException(400, "这个系列下没有本厂条目，品牌不能在这里修改（手册文件的品牌写在 .psv 头部 # brand:）")
    _refresh_entries()
    _note(request, f"{body.series} 品牌改为「{body.brand.strip()}」，{n} 条")
    return {"entries": n}


class FlowIn(BaseModel):
    source: str
    replace_id: str = ""


@admin.get("/flows")
def admin_flows() -> list[dict]:
    return flows.list(full=True)


@admin.post("/flows/check")
def admin_flows_check(body: FlowIn) -> dict:
    """Dry run: what would be saved, or what is wrong with the text."""
    try:
        from . import flows as flows_mod

        fs = flows_mod.parse(body.source)
    except FlowError as exc:
        return {"ok": False, "errors": exc.errors}
    return {"ok": True, "errors": [], "flows": [{"id": f["id"], "title": f["title"], "questions": sum(1 for n in f["nodes"].values() if n["type"] == "q"), "conclusions": sum(1 for n in f["nodes"].values() if n["type"] == "a")} for f in fs]}


@admin.put("/flows")
def admin_flows_save(body: FlowIn, request: Request) -> dict:
    try:
        f = flows.save(body.source, body.replace_id.strip())
    except FlowError as exc:
        raise HTTPException(400, "；".join(exc.errors[:6]))
    _note(request, f"保存排查流程《{f['title']}》")
    return f


@admin.delete("/flows/{flow_id}")
def admin_flows_delete(flow_id: str, request: Request) -> dict:
    try:
        res = flows.delete(flow_id)
    except KeyError:
        raise HTTPException(404, "没有这个流程")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _note(request, f"{'恢复内置' if res == 'restored' else '删除'}排查流程 {flow_id}")
    return {"result": res}


@admin.get("/attention")
def admin_attention(limit: int = 20) -> list[dict]:
    """Devices ranked by how much attention they need, with the reasons."""
    return risk.rank(equip.list(), equip.history(), events.read(int(time.time()) - 35 * 86400))[: max(1, min(limit, 200))]


@admin.get("/stats")
def admin_stats(days: int = 30) -> dict:
    res = stats.build(events.read(int(time.time()) - 730 * 86400), equip.history(), equip.list(), store.list_entries(), days)
    titles = {f["id"]: f["title"] for f in flows.list()}
    res["flows"] = [{**f, "title": titles.get(f["id"], f["id"] + "（已删除）")} for f in res["flows"]]
    return res


class NotifyIn(BaseModel):
    wecom: dict = {}
    smtp: dict = {}
    events: dict = {}


@admin.get("/notify")
def admin_notify_get() -> dict:
    return notifier.view()


@admin.put("/notify")
def admin_notify_put(body: NotifyIn, request: Request) -> dict:
    try:
        notifier.save(body.model_dump())
    except NotifyError as exc:
        raise HTTPException(400, str(exc))
    _note(request, "修改通知设置")
    return notifier.view()


@admin.post("/notify/test")
async def admin_notify_test(request: Request) -> dict:
    """Send a test message through every enabled channel and report each result."""
    res = await run_in_threadpool(notifier.send, "【故障查询】测试通知", f"这是一条测试消息，说明通知设置可用。发送人：{request.state.who}")
    if not res:
        raise HTTPException(400, "没有启用任何通知方式，请先勾选并保存")
    _note(request, "发送测试通知：" + "；".join(f"{k} {v}" for k, v in res.items()))
    return {"results": res}


class AccountIn(BaseModel):
    name: str | None = None
    perms: list[str] | None = None
    enabled: bool | None = None


def _reserved_names() -> set[str]:
    return {n for n, _, _ in settings.tokens} | {"管理员", "查看者", "现场", "未命名"}


@admin.get("/accounts")
def admin_accounts() -> dict:
    return {"accounts": accounts.list(), "perms": [{"id": k, "label": v} for k, v in PERMS.items()]}


@admin.post("/accounts")
def admin_account_add(body: AccountIn, request: Request) -> dict:
    """Make an account. Its token is returned this once; only a hash is kept."""
    try:
        acct, token = accounts.add(body.name or "", body.perms or [], _reserved_names())
    except AccountError as exc:
        raise HTTPException(400, str(exc))
    _note(request, f"新建账户 {acct['name']}，权限：{'、'.join(acct['perms']) or '只读'}")
    return {"account": acct, "token": token}


@admin.put("/accounts/{acct_id}")
def admin_account_update(acct_id: str, body: AccountIn, request: Request) -> dict:
    try:
        acct = accounts.update(acct_id, body.name, body.perms, body.enabled, _reserved_names())
    except AccountError as exc:
        raise HTTPException(400, str(exc))
    except KeyError:
        raise HTTPException(404, "账户不存在")
    _note(request, f"修改账户 {acct['name']}：权限 {'、'.join(acct['perms']) or '只读'}，{'启用' if acct['enabled'] else '已停用'}")
    return acct


@admin.post("/accounts/{acct_id}/reset-token")
def admin_account_reset(acct_id: str, request: Request) -> dict:
    try:
        token = accounts.reset_token(acct_id)
    except KeyError:
        raise HTTPException(404, "账户不存在")
    _note(request, "重置账户令牌（旧令牌立即失效）")
    return {"token": token}


@admin.delete("/accounts/{acct_id}")
def admin_account_delete(acct_id: str, request: Request) -> dict:
    try:
        acct = accounts.delete(acct_id)
    except KeyError:
        raise HTTPException(404, "账户不存在")
    _note(request, f"删除账户 {acct['name']}")
    return {"ok": True}


@admin.get("/usage")
def admin_usage() -> dict:
    """Codes people asked for that the library does not have, and the most asked codes."""
    return usage.report()


class DismissIn(BaseModel):
    key: str


@admin.post("/usage/dismiss")
def admin_usage_dismiss(body: DismissIn, request: Request) -> dict:
    usage.dismiss(body.key)
    _note(request, "忽略一条没查到的记录")
    return {"ok": True}


@admin.get("/undo")
def admin_undo_list() -> list[dict]:
    return snaps.list()


@admin.post("/undo")
def admin_undo(request: Request) -> dict:
    """Put back what the last bulk delete removed."""
    snap = snaps.take()
    if not snap:
        raise HTTPException(404, "没有可以撤销的清除记录")
    n_e = store.restore_entries(snap["entries"])
    n_c = candidates.restore(snap["candidates"])
    if n_e:
        _refresh_entries()
    _note(request, f"撤销「{snap['action']}」：恢复词条 {n_e}，待审核 {n_c}")
    return {"action": snap["action"], "entries": n_e, "candidates": n_c, "more": len(snaps.list())}


@admin.get("/audit")
def admin_audit(limit: int = 200) -> list[dict]:
    return audit.tail(max(1, min(limit, 1000)))


@admin.post("/restore")
async def admin_restore(request: Request, file: UploadFile = File(...)) -> dict:
    """Restore a backup zip (from 下载备份). The current state is saved first as a safety copy."""
    data = await file.read()
    if len(data) > settings.max_upload_mb * 1024 * 1024 * 5:
        raise HTTPException(413, "备份文件太大")
    try:
        res = await run_in_threadpool(store.restore_zip, data)
    except StoreError as exc:
        raise _bad(exc)
    candidates.reload()
    plans.reload()
    expert.reload()
    equip.reload()
    drawings.reload()
    flows.reload()
    _refresh_entries()
    _note(request, f"恢复备份 {file.filename}：词条 {res['entries']}，资料 {res['docs']}")
    return res


class LlmIn(BaseModel):
    provider: str
    model: str = ""
    api_key: str | None = None  # empty = keep the stored key
    clear_key: bool = False
    base_url: str = ""
    vision: bool = True
    profile: str = "auto"


def _llm_view() -> dict:
    return llmcfg.view(settings, llm.enabled, llm.model if llm.enabled else "")


@admin.get("/llm")
def admin_get_llm() -> dict:
    return _llm_view()


@admin.put("/llm")
def admin_set_llm(body: LlmIn) -> dict:
    """Choose the model used for fault answers and retrofit plans. provider=none: templates and library only."""
    provider = body.provider.strip().lower()
    if provider not in llmcfg.PROVIDERS:
        raise HTTPException(400, "不支持的模型类型")
    if body.profile not in llmcfg.PROFILES:
        raise HTTPException(400, "回答风格只能是 自动 / 精简 / 完整")
    base = body.base_url.strip().rstrip("/")
    if base and not re.match(r"^https?://[^\s]+$", base):
        raise HTTPException(400, "接口地址要以 http:// 或 https:// 开头")
    key = (body.api_key or "").strip()
    if key and (len(key) > 300 or re.search(r"\s", key)):
        raise HTTPException(400, "密钥格式不对（不能有空格或换行）")
    cfg = llmcfg.load(settings)
    cfg.update({"provider": provider, "model": body.model.strip()[:100], "vision": body.vision, "profile": body.profile})
    keys, bases = dict(cfg.get("keys") or {}), dict(cfg.get("bases") or {})
    if body.clear_key:
        keys.pop(provider, None)
    elif key:
        keys[provider] = key
    if provider != "none":
        if base:
            bases[provider] = base
        else:
            bases.pop(provider, None)
    cfg["keys"], cfg["bases"] = keys, bases
    llmcfg.save(settings, cfg)
    llmcfg.apply(settings, cfg)
    llm.refresh()
    return _llm_view()


@admin.post("/llm/test")
async def admin_test_llm() -> dict:
    """One tiny request with the saved options, so the admin sees at once whether the key and address work."""
    if not llm.enabled:
        return {"ok": False, "message": "当前是纯模板模式（没有启用大模型）；选择模型类型并填好密钥后再测试。"}
    started = time.monotonic()
    try:
        text = await llm.chat("你是连通性测试助手。", "请只回复两个字：正常", None, "image/jpeg", 30)
    except LLMError as exc:
        return {"ok": False, "message": f"连接失败：{str(exc)[:200]}"}
    return {"ok": True, "message": f"连接成功，用时 {time.monotonic() - started:.1f} 秒，模型回复：{text[:40]}", "model": llm.model}


@admin.get("/docs")
def admin_docs() -> list[dict]:
    return store.list_docs()


@admin.get("/docs/{doc_id}")
def admin_doc(doc_id: str) -> dict:
    try:
        return store.get_doc(doc_id)
    except KeyError:
        raise HTTPException(404, "资料不存在")


async def _read_limited(up: UploadFile) -> bytes:
    limit = int(settings.max_upload_mb * 1024 * 1024)
    buf = bytearray()
    while chunk := await up.read(1024 * 1024):
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(413, f"文件太大（上限 {settings.max_upload_mb:g} MB）：{up.filename}")
    return bytes(buf)


async def _ingest_files(doc_id: str, files: list[UploadFile], ai_read: bool) -> list[str]:
    """Store uploads; returns warnings. One bad file does not stop the others."""
    warnings: list[str] = []
    need_ocr = False
    for up in files:
        if not up.filename:
            continue
        try:
            data = await _read_limited(up)
            info = await run_in_threadpool(store.add_file, doc_id, up.filename, data)
        except StoreError as exc:
            warnings.append(f"{up.filename}：{exc}")
            continue
        if info["type"] == "pdf":
            if info.get("scanned"):
                if ocr.status()["pdf"] and settings.auto_ocr:
                    need_ocr = True
                    warnings.append(f"{up.filename}：这是扫描版 PDF，已开始用 OCR 识别文字（后台进行，约每页 1–3 秒），完成后可检索。")
                else:
                    warnings.append(f"{up.filename}：这是扫描版 PDF，没有可检索的文字。服务器装了 OCR 后，可在资料里点“识别扫描页（OCR）”。")
            else:
                warnings.append(f"{up.filename}：已读取 {info['pages']} 页文字，可按故障代码检索。")
        elif info["type"] == "image" and ai_read:
            if not llm.can_see:
                warnings.append(f"{up.filename}：未配置能看图的大模型，图片只作附件显示，不能按图中文字检索。请在“文字说明”里补充关键内容。")
                continue
            try:
                path, _ = store.file_path(doc_id, info["name"])
                text = await llm.chat("你是工业图纸转写助手。", DRAWING_PROMPT, path.read_bytes(), "image/jpeg", 1500)
                if text:
                    await run_in_threadpool(store.set_file_summary, doc_id, info["name"], text)
                    warnings.append(f"{up.filename}：已识别图中文字，请在资料详情里核对。")
            except LLMError as exc:
                log.warning("drawing read failed: %s", exc)
                warnings.append(f"{up.filename}：图片文字识别失败（图片已保存）。")
    if need_ocr:
        _start_ocr(doc_id, then_extract=settings.auto_extract)
    return warnings


@admin.post("/docs")
async def admin_create_doc(
    title: str = Form(""),
    kind: str = Form("note"),
    series: str = Form(""),
    codes: str = Form(""),
    text: str = Form(""),
    ai_read: bool = Form(True),
    auto_extract: bool = Form(True),
    files: list[UploadFile] = File(default=[]),
) -> dict:
    series_id = kb.canonical_series(series) if series.strip() else ""
    try:
        doc = await run_in_threadpool(store.create_doc, title, kind, series_id, codes, text)
    except StoreError as exc:
        raise _bad(exc)
    warnings = await _ingest_files(doc["id"], files, ai_read)
    job = _maybe_auto_extract(doc["id"]) if auto_extract else None
    if job:
        warnings.append("已开始在手册里查找故障码表，结果会出现在“待审核”里。")
    return {"doc": store.get_doc(doc["id"]), "warnings": warnings, "job": job}


@admin.put("/docs/{doc_id}")
async def admin_update_doc(
    doc_id: str,
    title: str = Form(""),
    kind: str = Form("note"),
    series: str = Form(""),
    codes: str = Form(""),
    text: str = Form(""),
    remove_files: str = Form(""),
    ai_read: bool = Form(True),
    files: list[UploadFile] = File(default=[]),
) -> dict:
    series_id = kb.canonical_series(series) if series.strip() else ""
    try:
        await run_in_threadpool(store.update_doc, doc_id, title, kind, series_id, codes, text)
        for name in [n.strip() for n in remove_files.split(",") if n.strip()]:
            try:
                await run_in_threadpool(store.remove_file, doc_id, name)
            except KeyError:
                pass
    except StoreError as exc:
        raise _bad(exc)
    except KeyError:
        raise HTTPException(404, "资料不存在")
    warnings = await _ingest_files(doc_id, files, ai_read)
    return {"doc": store.get_doc(doc_id), "warnings": warnings}


@admin.delete("/docs/{doc_id}")
def admin_delete_doc(doc_id: str, request: Request, purge: bool = False) -> dict:
    """Delete a document. Its pending candidates always go; the entries adopted from it only with purge=true."""
    try:
        title = store.get_doc(doc_id)["title"]
        store.delete_doc(doc_id)
    except KeyError:
        raise HTTPException(404, "资料不存在")
    cands = candidates.pop(doc_id=doc_id)
    ents: list[dict] = []
    if purge:
        ents = store.pop_auto_entries(doc_id, title)
        if ents:
            _refresh_entries()
    snaps.save(f"删除资料《{title}》", request.state.who, ents, cands)
    _note(request, f"删除资料《{title}》（词条 {len(ents)}，待审核 {len(cands)}；文件不可撤销）")
    return {"ok": True, "candidates": len(cands), "entries": len(ents), "undo": bool(ents or cands)}


@admin.get("/catalog")
def admin_catalog() -> list[dict]:
    """Official manuals we know a download link for, with whether they are already imported."""
    path = data_file(settings.data_dir, "manuals_catalog.json")
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        items = []
    have = {d["title"] for d in store.list_docs()}
    return [{**it, "imported": it["title"] in have} for it in items]


@admin.post("/import-url")
async def admin_import_url(url: str = Form(...), title: str = Form(""), series: str = Form("")) -> dict:
    try:
        url = importer.check_url(url)
    except importer.ImportError_ as exc:
        raise _bad(exc)
    title = (title.strip() or url.rsplit("/", 1)[-1])[:100]
    series_id = kb.canonical_series(series) if series.strip() else ""
    jid = importer.jobs.start(title)
    task = asyncio.create_task(importer.run_import(store, jid, url, title, series_id, int(settings.max_import_mb * 1048576)))
    _tasks.add(task)  # keep a reference so the task is not garbage collected
    task.add_done_callback(_tasks.discard)
    return {"job": jid}


@admin.get("/import-jobs")
def admin_import_jobs() -> list[dict]:
    return importer.jobs.list()


@admin.post("/scan-inbox")
async def admin_scan_inbox() -> dict:
    """Import files copied into <local>/inbox (works with the PDFs you download yourself)."""
    results = await _scan_and_extract()
    return {"results": results, "inbox": str(store.inbox_dir)}


@admin.get("/inbox")
def admin_inbox() -> dict:
    files = []
    if store.inbox_dir.is_dir():
        files = sorted(p.name for p in store.inbox_dir.iterdir() if p.is_file())
    return {"dir": str(store.inbox_dir), "files": files, "status": store.inbox_status}


@admin.post("/search-test")
async def admin_search_test(code: str = Form(""), text: str = Form(""), series: str = Form("")) -> dict:
    """Run the same retrieval a real query would, and show what the model would be given."""
    series_id = kb.resolve_series(series) if series.strip() else None
    codes, approx = kb.extract_codes(code)
    use = codes or approx
    entries = []
    for c in use:
        entries += kb.lookup(c, series_id)
    entry_dicts = [e.to_dict() for e in entries[:6]]
    hits = await run_in_threadpool(_site_search, use, entry_dicts, text, series_id, 8)
    return {
        "codes": use,
        "series": series_id,
        "params": _fault_params(entry_dicts),
        "entries": [{"series": e["series"], "code": e["code"], "name": e["name"]} for e in entry_dicts],
        "hits": hits,
    }


class SiteIn(BaseModel):
    title: str | None = None  # None = keep the stored title (so the drawings switch can be saved on its own)
    subtitle: str | None = None
    drawings_download: bool | None = None  # None = leave the switch as it is


@admin.get("/site")
def admin_get_site() -> dict:
    return {**_site(), "default_title": settings.site_title or DEFAULT_TITLE, "default_subtitle": DEFAULT_SUBTITLE}


@admin.put("/site")
def admin_set_site(body: SiteIn, request: Request) -> dict:
    """Empty title = go back to the .env / built-in default."""
    try:
        old = json.loads(_site_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    data = {"title": str(old.get("title", "")) if body.title is None else " ".join(body.title.split())[:40]}
    if body.subtitle is not None:
        data["subtitle"] = " ".join(body.subtitle.split())[:80]
    elif body.title is None and "subtitle" in old:
        data["subtitle"] = old["subtitle"]
    data["drawings_download"] = bool(old.get("drawings_download")) if body.drawings_download is None else body.drawings_download
    Path(settings.local_dir).mkdir(parents=True, exist_ok=True)
    tmp = _site_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_site_path())
    if body.drawings_download is not None and bool(old.get("drawings_download")) != body.drawings_download:
        _note(request, "开放图纸下载" if body.drawings_download else "关闭图纸下载（只能预览）")
    return _site()


class CandIn(BaseModel):
    code: str = ""
    name: str = ""
    cause: str = ""
    remedy: str = ""
    reset: str = ""
    series: str = ""
    brand: str = ""


class AcceptIn(BaseModel):
    ids: list[str] = []
    doc: str = ""
    series: str = ""
    brand: str = ""


def _to_int(v: str) -> int | None:
    v = (v or "").strip()
    return int(v) if v.isdigit() else None


@admin.post("/docs/{doc_id}/extract")
async def admin_extract(
    doc_id: str,
    request: Request,
    mode: str = Form("auto"),
    brand: str = Form(""),
    series: str = Form(""),
    page_from: str = Form(""),
    page_to: str = Form(""),
    auto_accept: bool = Form(False),
    clear_old: bool = Form(False),
) -> dict:
    """Find the fault table in an uploaded manual and turn it into entries (any brand).

    clear_old=true first removes what an earlier extraction of this manual left behind (pending and adopted);
    without it, codes that were already adopted are skipped on adoption, so bad old entries would stay.
    """
    try:
        title = store.get_doc(doc_id)["title"]
    except KeyError:
        raise HTTPException(404, "资料不存在")
    if clear_old:
        _clear_extracted(doc_id, title, request)
    if mode not in ("auto", "rule", "llm"):
        mode = "auto"
    if mode == "llm" and not llm.enabled:
        raise HTTPException(400, "没有配置大模型，请改用规则提取")
    return {"job": _start_extract(doc_id, mode, brand, series, _to_int(page_from), _to_int(page_to), auto_accept)}


@admin.get("/candidates")
def admin_candidates(doc: str = "") -> list[dict]:
    return candidates.list(doc or None)


@admin.put("/candidates/{cid}")
def admin_update_candidate(cid: str, body: CandIn) -> dict:
    try:
        return candidates.update(cid, body.model_dump(exclude_unset=True))
    except KeyError:
        raise HTTPException(404, "候选条目不存在")


@admin.delete("/candidates/{cid}")
def admin_delete_candidate(cid: str) -> dict:
    candidates.pop(ids=[cid])
    return {"ok": True}


@admin.post("/candidates/accept")
async def admin_accept_candidates(body: AcceptIn) -> dict:
    """Enable reviewed candidates: the chosen ids, or every candidate of a document."""
    pool = candidates.list(body.doc or None)
    if body.ids:
        pool = [c for c in pool if c["id"] in set(body.ids)]
    elif not body.doc:
        raise HTTPException(400, "请选择要采用的条目")
    added, skipped, errors, done = await run_in_threadpool(_accept, pool, body.series, body.brand)
    candidates.pop(ids=done)
    return {"added": added, "skipped": skipped, "errors": errors[:20]}


@admin.post("/candidates/discard")
def admin_discard_candidates(body: AcceptIn, request: Request) -> dict:
    gone = candidates.pop(ids=body.ids or None, doc_id=body.doc or None)
    snaps.save("丢弃待审核条目", request.state.who, [], gone)
    _note(request, f"丢弃待审核 {len(gone)} 条")
    return {"removed": len(gone), "undo": bool(gone)}


@admin.post("/reload")
def admin_reload() -> dict:
    """Re-read the manual files in data/ after editing them by hand."""
    kb.load()
    return {"series": len(kb.series), "entries": len(kb.entries)}


@admin.get("/export")
def admin_export() -> FileResponse:
    """Backup: a zip of everything the admin entered (entries, notes, drawings, PDFs)."""
    fd, tmp = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    store.export_zip(Path(tmp))
    stamp = time.strftime("%Y%m%d-%H%M")
    return FileResponse(
        tmp,
        media_type="application/zip",
        filename=f"fault-assistant-local-{stamp}.zip",
        background=BackgroundTask(os.unlink, tmp),
    )


class AutoBackupIn(BaseModel):
    enabled: bool | None = None
    days: int | None = None


def _backups_view() -> dict:
    return {"items": autobackup.list(), "config": autobackup.config()}


@admin.get("/backups")
def admin_backups() -> dict:
    return _backups_view()


@admin.put("/backups/config")
def admin_backups_config(body: AutoBackupIn, request: Request) -> dict:
    try:
        cfg = autobackup.set_config(body.enabled, body.days)
    except autobackup_mod.BackupError as exc:
        raise HTTPException(400, str(exc))
    _note(request, f"自动备份设置：{'开启' if cfg['enabled'] else '关闭'}，保留 {cfg['days']} 天")
    return _backups_view()


@admin.post("/backups/run")
async def admin_backups_run(request: Request) -> dict:
    try:
        rec = await run_in_threadpool(autobackup.run, "auto")
    except autobackup_mod.BackupError as exc:
        raise HTTPException(400, str(exc))
    await run_in_threadpool(autobackup.prune)
    _note(request, f"立即备份 {rec['name']}")
    return _backups_view()


@admin.get("/backups/{name}")
def admin_backup_file(name: str) -> FileResponse:
    try:
        path = autobackup.path(name)
    except KeyError:
        raise HTTPException(404, "没有这个备份")
    return FileResponse(path, media_type="application/zip", filename=name)


routes_equipment.install(app, admin, equip, SimpleNamespace(kb=kb, store=store, note=_note, fault_logged=_fault_logged))
routes_drawings.install(app, admin, equip, drawings, SimpleNamespace(note=_note, download_open=lambda: _site()["drawings_download"], card=lambda dev: routes_equipment.device_card(equip, store, dev)))
app.include_router(admin)




_static = BUNDLE_DIR / "app" / "static"
app.mount("/", StaticFiles(directory=_static, html=True), name="static")
