"""Background jobs that turn manuals into fault-code candidates (OCR, rule/LLM extraction, inbox scan)."""
from __future__ import annotations

import asyncio

from starlette.concurrency import run_in_threadpool

from . import importer, ocr
from .extract import (
    quality_warnings,
    guess_brand,
    LLM_PROMPT,
    LLM_SYSTEM,
    detect_brand_series,
    locate_pages,
    parse_rules,
    verify_llm_entries,
)
from .kb import norm
from .llm import LLMError, parse_json_object
from .store import StoreError

from .deps import candidates, kb, llm, log, settings, store
from .core import _catalog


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


_tasks: set = set()
