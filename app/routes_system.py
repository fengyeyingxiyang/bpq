"""Admin: login ping, notifications, accounts, usage, LLM settings, site title."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from fastapi import BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from . import llmcfg, ocr
from .accounts import PERMS, AccountError
from .notify import NotifyError
from . import risk, stats
from .kb import RESET_LABELS
from .llm import LLMError
from .store import KINDS

from .deps import accounts, equip, events, flows, kb, llm, notifier, settings, snaps, store, usage
from .core import DEFAULT_SUBTITLE, DEFAULT_TITLE, _client_ip, _note, _site, _site_path, admin, public
from .site_access import (
    COOKIE_NAME, COOKIE_TTL, access_status, clear_unlock_failures,
    configure_access, issue_access_cookie, record_unlock_failure,
    unlock_rate_limited, verify_access_code,
)


def _request_server_shutdown(server) -> None:
    """Ask Uvicorn to complete its normal graceful shutdown sequence."""
    server.should_exit = True


@admin.post("/shutdown", status_code=202)
def admin_shutdown(request: Request, background_tasks: BackgroundTasks) -> dict:
    """Gracefully stop the local BPQ server; only an administrator may do this."""
    if request.state.role != "admin":
        raise HTTPException(403, "只有管理员令牌可以关闭程序")
    server = getattr(request.app.state, "uvicorn_server", None)
    if server is None or not hasattr(server, "should_exit"):
        raise HTTPException(409, "当前启动方式没有可控的服务实例，无法从页面关闭程序")
    _note(request, "管理员请求关闭程序")
    background_tasks.add_task(_request_server_shutdown, server)
    return {"ok": True, "message": "关闭请求已收到，程序正在安全停止。不会删除资料和配置；需要在服务器上重新启动程序才能恢复。"}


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


class SiteIn(BaseModel):
    title: str | None = None  # None = keep the stored title (so the drawings switch can be saved on its own)
    subtitle: str | None = None
    drawings_download: bool | None = None  # None = leave the switch as it is

class SiteAccessIn(BaseModel):
    enabled: bool = False
    access_code: str | None = None  # empty = keep the current code


class AccessUnlockIn(BaseModel):
    code: str


@admin.get("/site/access")
def admin_get_site_access() -> dict:
    return access_status(_site_path())


@admin.put("/site/access")
def admin_set_site_access(body: SiteAccessIn, request: Request) -> dict:
    try:
        result = configure_access(_site_path(), body.enabled, body.access_code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _note(request, "开启首页访问限制" if body.enabled else "关闭首页访问限制")
    return result


@public.post("/api/access/unlock")
def public_access_unlock(body: AccessUnlockIn, request: Request) -> JSONResponse:
    ip = _client_ip(request)
    if unlock_rate_limited(ip):
        raise HTTPException(429, "访问码错误次数过多，请 5 分钟后再试")
    if not access_status(_site_path())["enabled"]:
        raise HTTPException(409, "首页访问限制当前未开启，请刷新页面")
    if not verify_access_code(_site_path(), body.code):
        record_unlock_failure(ip)
        raise HTTPException(401, "访问码不正确，请重新输入")
    clear_unlock_failures(ip)
    response = JSONResponse({"ok": True})
    response.set_cookie(
        key=COOKIE_NAME,
        value=issue_access_cookie(_site_path()),
        max_age=COOKIE_TTL,
        path="/",
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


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
    # Preserve settings owned by other modules (notably the homepage access-code hash).
    data = dict(old)
    data["title"] = str(old.get("title", "")) if body.title is None else " ".join(body.title.split())[:40]
    if body.subtitle is not None:
        data["subtitle"] = " ".join(body.subtitle.split())[:80]
    elif "subtitle" not in data and body.title is None:
        data["subtitle"] = DEFAULT_SUBTITLE
    data["drawings_download"] = bool(old.get("drawings_download")) if body.drawings_download is None else body.drawings_download
    Path(settings.local_dir).mkdir(parents=True, exist_ok=True)
    tmp = _site_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_site_path())
    if body.drawings_download is not None and bool(old.get("drawings_download")) != body.drawings_download:
        _note(request, "开放图纸下载" if body.drawings_download else "关闭图纸下载（只能预览）")
    return _site()
