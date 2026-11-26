"""Pieces every route module uses: routers, admin login check, audit note, rate limit, site title."""
from __future__ import annotations

import hmac
import json
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from pydantic import BaseModel

from .config import data_file
from .accounts import allowed, missing_text, required

from .deps import accounts, equip, kb, notifier, settings, store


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


def _catalog() -> list[dict]:
    try:
        return json.loads(data_file(settings.data_dir, "manuals_catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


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


public = APIRouter()
admin = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(400, str(exc))


def _refresh_entries() -> None:
    kb.set_local(store.entry_objects())


class TextIn(BaseModel):
    text: str


async def _read_limited(up: UploadFile) -> bytes:
    limit = int(settings.max_upload_mb * 1024 * 1024)
    buf = bytearray()
    while chunk := await up.read(1024 * 1024):
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(413, f"文件太大（上限 {settings.max_upload_mb:g} MB）：{up.filename}")
    return bytes(buf)


def _to_int(v: str) -> int | None:
    v = (v or "").strip()
    return int(v) if v.isdigit() else None
