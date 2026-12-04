"""Inverter fault-code assistant: FastAPI app serving the API, the mobile web page and the admin API.

The code is split by area: deps.py (shared objects), core.py (routers, login, audit note), routes_*.py (endpoints),
extract_jobs.py (manual extraction jobs). This file builds the app, the background loops and mounts everything."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import time

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from types import SimpleNamespace

from . import ocr, risk, routes_drawings, routes_equipment, routes_upgrade, version  # noqa: F401
from .config import BUNDLE_DIR
from .site_access import COOKIE_NAME, LOGIN_HTML, access_status, valid_access_cookie
from .llm import LLMError  # noqa: F401
from .prompts import SMALL_SYSTEM_PROMPT, plain_answer  # noqa: F401

from .deps import (  # noqa: F401  (everything stays importable as main.<name>: tests and tools patch these objects)
    _SERIES_META, _load_series_meta, accounts, audit, autobackup, candidates, diagnoses, drawings, equip, events, expert, flows, kb, llm, log, notifier, plans, settings, snaps, store, usage,
)
from .core import (  # noqa: F401
    DEFAULT_SUBTITLE, DEFAULT_TITLE, TextIn, _admin_fail, _bad, _catalog, _check_rate, _client_ip, _fault_logged, _hits, _note, _read_limited, _refresh_entries, _site, _site_path, _to_int,
    admin, public, require_admin,
)
from .extract_jobs import ExtractError, MAX_LLM_PAGES, _accept, _extract_sem, _llm_extract, _maybe_auto_extract, _ocr_sem, _run_extract, _run_ocr, _scan_and_extract, _set_job, _start_extract, _start_ocr, _tasks  # noqa: F401  (kept importable as main.<name>)
from .routes_public import FlowFeedback, _BARE_PARAM_RE, _NOT_PARAMS, _PARAM_RE, _build_prompt, _fault_params, _plan_prompt, _prepare_image, _site_search, diagnose, diagnose_chat, doc_file, flows_feedback, flows_get, flows_groups, flows_list, health, retrofit_plan, series, site  # noqa: F401  (kept importable as main.<name>)
from .routes_cases import CaseIn, MAX_PENDING_CASES, admin_approve_case, confirm_case, record_case  # noqa: F401  (kept importable as main.<name>)
from .routes_docs import AcceptIn, CandIn, _clear_extracted, _ingest_files, admin_accept_candidates, admin_candidates, admin_catalog, admin_clear_extracted, admin_create_doc, admin_delete_candidate, admin_delete_doc, admin_discard_candidates, admin_doc, admin_doc_page, admin_doc_page_image, admin_docs, admin_extract, admin_import_jobs, admin_import_url, admin_inbox, admin_ocr, admin_scan_inbox, admin_search_test, admin_update_candidate, admin_update_doc  # noqa: F401  (kept importable as main.<name>)
from .routes_entries import CSV_COLUMNS, EntryIn, SeriesBrand, SeriesCategory, SeriesMerge, _CSV_ALIASES, admin_add_entry, admin_delete_entry, admin_entries, admin_entries_csv, admin_import_csv, admin_purge_auto_entries, admin_series, admin_series_brand, admin_series_category, admin_series_merge, admin_update_entry  # noqa: F401  (kept importable as main.<name>)
from .routes_knowledge import FlowIn, _expert_doc, _knowledge_endpoints, _plans_doc, admin_expert_check, admin_expert_save_text, admin_expert_text, admin_flows, admin_flows_check, admin_flows_delete, admin_flows_save, admin_plans_check, admin_plans_save_text, admin_plans_text  # noqa: F401  (kept importable as main.<name>)
from .routes_system import AccountIn, DismissIn, LlmIn, NotifyIn, SiteIn, _llm_view, _reserved_names, admin_account_add, admin_account_delete, admin_account_reset, admin_account_update, admin_accounts, admin_attention, admin_get_llm, admin_get_site, admin_notify_get, admin_notify_put, admin_notify_test, admin_ping, admin_set_llm, admin_set_site, admin_shutdown, admin_stats, admin_test_llm, admin_usage, admin_usage_dismiss  # noqa: F401  (kept importable as main.<name>)
from .routes_backup import AutoBackupIn, _backups_view, admin_audit, admin_backup_file, admin_backups, admin_backups_config, admin_backups_run, admin_export, admin_reload, admin_restore, admin_undo, admin_undo_list  # noqa: F401  (kept importable as main.<name>)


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


@app.middleware("http")
async def _audit_admin_changes(request: Request, call_next):
    path = request.url.path
    # The administrator's own console/API must remain reachable so the gate can be managed.
    is_admin_path = path == "/admin" or path.startswith("/admin/") or path == "/api/admin" or path.startswith("/api/admin/")
    is_unlock_path = path.rstrip("/") == "/api/access/unlock"
    public_assets = {"/sw.js", "/manifest.json", "/icon-192.png", "/icon-512.png", "/calc.js", "/favicon.ico"}
    protected_path = (
        path in {"/", "/index.html", "/tools.html"}
        or path.startswith("/api/")
    )
    if (
        not is_admin_path
        and not is_unlock_path
        and path not in public_assets
        and protected_path
        and access_status(_site_path())["enabled"]
        and not valid_access_cookie(_site_path(), request.cookies.get(COOKIE_NAME))
    ):
        no_cache = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}
        if request.method in ("GET", "HEAD") and path in {"/", "/index.html", "/tools.html"}:
            return HTMLResponse(LOGIN_HTML, headers=no_cache)
        if path.startswith("/api/"):
            return JSONResponse({"detail": "请先输入访问码，通过验证后再访问首页功能"}, status_code=401, headers=no_cache)
        return Response("需要访问码验证", status_code=401, headers=no_cache)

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


app.include_router(public)
routes_equipment.install(app, admin, equip, SimpleNamespace(kb=kb, store=store, note=_note, fault_logged=_fault_logged))


routes_drawings.install(app, admin, equip, drawings, SimpleNamespace(note=_note, download_open=lambda: _site()["drawings_download"], card=lambda dev: routes_equipment.device_card(equip, store, dev)))


app.include_router(admin)


_static = BUNDLE_DIR / "app" / "static"


app.mount("/", StaticFiles(directory=_static, html=True), name="static")
