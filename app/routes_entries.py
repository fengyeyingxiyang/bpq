"""Admin: fault entries (add/edit/delete/CSV import and export) and series management."""
from __future__ import annotations

import csv
import io
import json

from fastapi import File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from .kb import CATEGORIES, RESET_LABELS, norm
from .store import StoreError

from .deps import _SERIES_META, _load_series_meta, candidates, equip, kb, snaps, store
from .core import _bad, _note, _refresh_entries, admin


class EntryIn(BaseModel):
    series: str
    code: str
    name: str = ""
    cause: str = ""
    remedy: str = ""
    reset: str = ""
    brand: str | None = None  # None = keep what is stored (edit) / guess from the model name (new)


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


@admin.post("/entries/purge-auto")
def admin_purge_auto_entries(request: Request) -> dict:
    """Remove every entry extracted from a manual (typed-in entries stay)."""
    gone = store.pop_auto_entries()
    if gone:
        _refresh_entries()
    snaps.save("清除全部自动提取词条", request.state.who, gone, [])
    _note(request, f"清除全部自动提取词条 {len(gone)} 条")
    return {"entries": len(gone), "undo": bool(gone)}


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
