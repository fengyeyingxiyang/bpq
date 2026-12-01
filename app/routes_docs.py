"""Admin: manuals (upload, OCR, pages), extraction candidates, catalog, inbox, search test."""
from __future__ import annotations

import asyncio
import io
import json

from fastapi import File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .config import data_file
from . import importer, ocr
from .prompts import DRAWING_PROMPT
from .llm import LLMError
from .store import StoreError

from .deps import candidates, kb, llm, log, settings, snaps, store
from .core import _bad, _note, _read_limited, _refresh_entries, _to_int, admin
from .extract_jobs import _accept, _maybe_auto_extract, _scan_and_extract, _start_extract, _start_ocr, _tasks
from .routes_public import _fault_params, _site_search, _localize_drive_source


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


@admin.get("/docs")
def admin_docs() -> list[dict]:
    return store.list_docs()


@admin.get("/docs/{doc_id}")
def admin_doc(doc_id: str) -> dict:
    try:
        return store.get_doc(doc_id)
    except KeyError:
        raise HTTPException(404, "资料不存在")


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
    localized = [_localize_drive_source(it, "url") for it in items if isinstance(it, dict)]
    return [{**it, "imported": it.get("title_original", it["title"]) in have or it["title"] in have} for it in localized]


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
    # Match the public diagnosis path: selected models constrain both code
    # extraction (including fuzzy candidates) and exact lookup. Never fall back
    # to another series merely because this series has no matching entry.
    codes, approx = kb.extract_codes(code, series_id)
    use = codes or approx
    entries = []
    for c in use:
        entries += kb.lookup(c, series_id, strict=bool(series_id))
    entry_dicts = [e.to_dict() for e in entries[:6]]
    hits = await run_in_threadpool(_site_search, use, entry_dicts, text, series_id, 8)
    return {
        "codes": use,
        "series": series_id,
        "params": _fault_params(entry_dicts),
        "entries": [{"series": e["series"], "code": e["code"], "name": e["name"]} for e in entry_dicts],
        "hits": hits,
    }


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
