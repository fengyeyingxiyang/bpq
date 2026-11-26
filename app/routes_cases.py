"""Field cases recorded by users, and the admin approval of them."""
from __future__ import annotations


from fastapi import HTTPException, Request
from pydantic import BaseModel

from .store import StoreError

from .deps import audit, equip, events, kb, notifier, settings, store
from .core import _bad, _check_rate, _client_ip, _fault_logged, _note, _refresh_entries, admin, public


MAX_PENDING_CASES = 200


class CaseIn(BaseModel):
    series: str
    code: str
    cause: str = ""
    remedy: str = ""
    reporter: str = ""
    equipment: str = ""  # id of the device it happened on (optional): also goes into that device's fault history


@public.post("/api/cases")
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


@public.post("/api/cases/{entry_id}/confirm")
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
