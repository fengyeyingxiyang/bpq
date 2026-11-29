"""Field cases recorded by users, and the admin approval of them."""
from __future__ import annotations


from fastapi import HTTPException, Request
from pydantic import BaseModel

from .store import StoreError

from .deps import audit, diagnoses, equip, events, kb, notifier, settings, store
from .core import _bad, _check_rate, _client_ip, _fault_logged, _note, _refresh_entries, admin, public


MAX_PENDING_CASES = 200


class CaseIn(BaseModel):
    series: str = ""
    code: str = ""
    cause: str = ""
    remedy: str = ""
    evidence: str = ""  # measured values / verification facts from the repair
    reporter: str = ""
    equipment: str = ""  # id of the device it happened on (optional): also goes into that device's fault history
    session_id: str = ""  # attach the actual repair result to a conversational diagnosis session


@public.post("/api/cases")
def record_case(body: CaseIn, request: Request) -> dict:
    """Maintenance staff record what the fault really was and what fixed it (shown first on later queries)."""
    if not settings.cases_enabled:
        raise HTTPException(403, "管理员关闭了现场案例记录")
    _check_rate(request)
    session = diagnoses.get(body.session_id) if body.session_id else None
    if body.session_id and not session:
        raise HTTPException(404, "诊断会话不存在或已过期，请重新发起查询")
    if session and session.get("status") != "active":
        raise HTTPException(409, "这次诊断已经登记过维修结果")
    series_value = body.series.strip() or (session.get("series", "") if session else "")
    session_codes = (session.get("codes") or []) if session else []
    code_value = body.code.strip() or (session_codes[0] if session_codes else (session.get("code", "") if session else ""))
    equipment_id = (session.get("equipment", "") if session else "") or body.equipment.strip()
    if not series_value or not code_value:
        raise HTTPException(400, "记录维修经验需要填写设备系列和故障代码；没有识别到代码时可手动补填")
    if settings.case_review and sum(1 for e in store.list_entries() if e.get("pending")) >= MAX_PENDING_CASES:
        raise HTTPException(429, "待审核的案例太多了，请先通知管理员处理")
    if len(body.cause.strip()) < 2 and len(body.remedy.strip()) < 2:
        raise HTTPException(400, "请写一下实际原因或处理办法")
    series_id = kb.canonical_series(series_value) if series_value else ""
    known = kb.lookup(code_value, series_id or None)
    name = next((e.name for e in known if e.name), "") or "现场案例"
    repair_claim = ""
    if body.session_id:
        try:
            _, repair_claim = diagnoses.claim_repair(body.session_id)
        except KeyError:
            raise HTTPException(404, "诊断会话不存在或已过期，请重新发起查询")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    try:
        cause = body.cause.strip()[:900]
        evidence = body.evidence.strip()[:800]
        if evidence:
            cause = (cause + "\n现场测量/核验：" + evidence).strip()
        entry, new = store.add_case({"series": series_id, "code": code_value, "name": name, "cause": cause, "remedy": body.remedy, "reporter": body.reporter}, review=settings.case_review)
    except StoreError as exc:
        if repair_claim:
            diagnoses.release_repair(body.session_id, repair_claim)
        raise _bad(exc)
    except Exception:
        if repair_claim:
            diagnoses.release_repair(body.session_id, repair_claim)
        raise
    if body.session_id:
        # Persist completion immediately after the repair entry. Subsequent ancillary
        # updates must not leave a saved case attached to an apparently active session.
        diagnoses.complete(body.session_id, {
            "case_id": entry["id"], "code": entry["code"], "series": entry["series"],
            "cause": entry["cause"], "evidence": body.evidence.strip()[:1200],
            "remedy": entry["remedy"], "pending": bool(entry.get("pending")),
        }, claim_token=repair_claim)
    _refresh_entries()
    if equipment_id:
        try:
            row = equip.log_add(equipment_id, {"code": entry["code"], "cause": entry["cause"], "remedy": entry["remedy"], "reporter": entry.get("reporter", ""), "case_id": entry["id"]})
            _fault_logged(equipment_id, row)
        except (KeyError, ValueError):
            pass  # an unknown device never blocks recording the case itself
    try:
        dev_tag = equip.get(equipment_id)["tag"] if equipment_id else ""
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
