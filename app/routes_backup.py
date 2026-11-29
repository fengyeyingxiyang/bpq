"""Admin: undo, audit log, backups (download, restore, automatic), reload."""
from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

from fastapi import File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from . import autobackup as autobackup_mod
from .store import StoreError

from .deps import audit, autobackup, candidates, diagnoses, drawings, equip, expert, flows, kb, plans, settings, snaps, store
from .core import _bad, _note, _refresh_entries, admin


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
    diagnoses.reload()
    candidates.reload()
    plans.reload()
    expert.reload()
    equip.reload()
    drawings.reload()
    flows.reload()
    _refresh_entries()
    _note(request, f"恢复备份 {file.filename}：词条 {res['entries']}，资料 {res['docs']}")
    return res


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
