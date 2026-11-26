"""Drawing endpoints: ordinary users search by equipment number and preview; originals only if the switch is on."""
from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .drawings import KINDS, MAX_BYTES, DrawingError, Drawings
from .equipment import Equipment
from .kb import norm

_convert = asyncio.Semaphore(1)  # one DXF/PDF conversion at a time keeps a small PC responsive


class DrawingIn(BaseModel):
    title: str
    kind: str = ""
    tags: str = ""


def _group(tag: str, shown: str, dev: dict | None, drawings: list[dict], card: dict | None = None) -> dict:
    return {
        "device": card,
        "id": (dev or {}).get("id", ""),
        "tag": shown or tag,
        "name": (dev or {}).get("name", ""),
        "location": (dev or {}).get("location", ""),
        "in_ledger": dev is not None,
        "drawings": [{k: v for k, v in d.items() if k != "versions"} for d in drawings],
    }


def install(app: FastAPI, admin: APIRouter, equip: Equipment, drawings: Drawings, ctx: SimpleNamespace) -> None:
    """ctx: note(request, text), download_open() -> bool, card(dev) -> dict (the device home page data)"""

    def _devices() -> dict[str, dict]:
        return {norm(d["tag"]): d for d in equip.list()}

    # ------------------------------------------------------------ public
    @app.get("/api/drawings/search")
    def public_search(q: str = "") -> dict:
        """Equipment number (251) -> that device and its drawings. Partial numbers list the devices that match."""
        q = q.strip()[:40]
        devs = _devices()
        tags = drawings.tags()
        counts = drawings.counts()
        if not q:
            return {"download": ctx.download_open(), "groups": [], "total": len(tags)}
        n = norm(q)
        exact = [k for k in set(tags) | set(devs) if k == n]
        by_title = drawings.tags_matching(q) if not n.isdigit() else set()  # "主回路" finds drawings by their name or type
        rest = sorted((k for k in set(tags) | set(devs) if k != n and (k.startswith(n) or (len(n) >= 2 and n in k) or n in norm(devs.get(k, {}).get("name", "")) or k in by_title)),
                      key=lambda k: (not k.startswith(n), k))
        keys = exact + rest[:30]
        out = []
        for k in keys:
            dev = devs.get(k)
            shown = tags.get(k) or (dev or {}).get("tag") or q
            if k in exact or counts.get(k):
                card = ctx.card(dev) if dev is not None and k in exact else None
                out.append(_group(k, shown, dev, drawings.by_tag(shown) if counts.get(k) else [], card))
        return {"download": ctx.download_open(), "groups": out, "total": len(tags)}

    @app.get("/api/drawings/{did}/preview")
    def public_preview(did: str, page: int = 1) -> Response:
        try:
            body, media = drawings.preview(did, None, page)
        except KeyError:
            raise HTTPException(404, "图纸不存在")
        except DrawingError as exc:
            raise HTTPException(404, str(exc))
        except Exception as exc:
            raise HTTPException(500, f"预览生成失败：{str(exc)[:80]}")
        return Response(body, media_type=media, headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})

    @app.get("/api/drawings/{did}/file")
    def public_file(did: str) -> FileResponse:
        if not ctx.download_open():
            raise HTTPException(403, "管理员没有开放图纸下载，只能在线预览")
        try:
            path, name = drawings.file(did)
        except KeyError:
            raise HTTPException(404, "图纸不存在")
        return FileResponse(path, filename=name, media_type="application/octet-stream")

    @app.get("/api/drawings/qr")
    def qr(request: Request, tag: str = "") -> Response:
        """A QR code that opens the drawings page of one equipment number (for a label on the equipment)."""
        import segno

        tag = tag.strip()[:40]
        if not tag:
            raise HTTPException(400, "缺少设备编号")
        url = f"{str(request.base_url).rstrip('/')}/?eq={quote(tag)}"
        buf = io.BytesIO()
        segno.make(url, error="m").save(buf, kind="svg", scale=6, border=2, xmldecl=False)
        return Response(buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    # ------------------------------------------------------------ admin
    @admin.get("/drawings")
    def admin_list() -> dict:
        counts = drawings.counts()
        devs = equip.list()
        known = {norm(d["tag"]) for d in devs}
        return {"items": drawings.list(True), "kinds": KINDS, "download": ctx.download_open(), "max_mb": MAX_BYTES // 1024 // 1024,
                # for the admin page: ledger devices and how many drawings each has; drawing numbers the ledger does not know
                "devices": [{"tag": d["tag"], "name": d["name"], "n": counts.get(norm(d["tag"]), 0)} for d in devs],
                "unknown_tags": sorted((t for k, t in drawings.tags().items() if k not in known), key=lambda x: (len(x), x))}

    async def _read(file: UploadFile) -> bytes:
        data = await file.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise HTTPException(413, f"文件太大（上限 {MAX_BYTES // 1024 // 1024}MB）")
        return data

    @admin.post("/drawings")
    async def admin_add(request: Request, title: str = Form(""), kind: str = Form(""), tags: str = Form(""), note: str = Form(""), batch: str = Form(""), file: UploadFile = File(...)) -> dict:
        """batch="1": skip a file that is already stored for these numbers, add a new version when only the file differs.
        The reply then carries "action": new / version / skipped."""
        data = await _read(file)
        try:
            async with _convert:
                if batch:
                    rec, action = await run_in_threadpool(drawings.add_smart, title, kind, tags, file.filename or "", data, note)
                else:
                    rec, action = await run_in_threadpool(drawings.add, title, kind, tags, file.filename or "", data, note), "new"
        except DrawingError as exc:
            raise HTTPException(400, str(exc))
        if action != "skipped":
            ctx.note(request, f"{'批量' if batch else ''}{'上传新版本' if action == 'version' else '上传图纸'} {rec['title']}（设备 {'、'.join(rec['tags'][:5])}）")
        return {**rec, "action": action}

    @admin.post("/drawings/{did}/versions")
    async def admin_version(did: str, request: Request, note: str = Form(""), file: UploadFile = File(...)) -> dict:
        data = await _read(file)
        try:
            async with _convert:
                rec = await run_in_threadpool(drawings.add_version, did, file.filename or "", data, note)
        except KeyError:
            raise HTTPException(404, "图纸不存在")
        except DrawingError as exc:
            raise HTTPException(400, str(exc))
        ctx.note(request, f"图纸 {rec['title']} 上传新版本 v{rec['current']['v']}")
        return rec

    @admin.put("/drawings/{did}")
    def admin_update(did: str, body: DrawingIn, request: Request) -> dict:
        try:
            rec = drawings.update(did, body.title, body.kind, body.tags)
        except KeyError:
            raise HTTPException(404, "图纸不存在")
        except DrawingError as exc:
            raise HTTPException(400, str(exc))
        ctx.note(request, f"修改图纸 {rec['title']}")
        return rec

    @admin.delete("/drawings/{did}")
    def admin_delete(did: str, request: Request) -> dict:
        try:
            rec = drawings.delete(did)
        except KeyError:
            raise HTTPException(404, "图纸不存在")
        ctx.note(request, f"移除图纸 {rec['title']}（文件仍保留在 local/drawings 目录）")
        return {"ok": True}

    @admin.get("/drawings/{did}/preview")
    async def admin_preview(did: str, v: int | None = None, page: int = 1) -> Response:
        try:
            async with _convert:
                body, media = await run_in_threadpool(drawings.preview, did, v, page)
        except KeyError:
            raise HTTPException(404, "图纸不存在")
        except DrawingError as exc:
            raise HTTPException(404, str(exc))
        return Response(body, media_type=media, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @admin.get("/drawings/{did}/file")
    def admin_file(did: str, v: int | None = None) -> FileResponse:
        try:
            path, name = drawings.file(did, v)
        except KeyError:
            raise HTTPException(404, "图纸不存在")
        return FileResponse(path, filename=name, media_type="application/octet-stream")
