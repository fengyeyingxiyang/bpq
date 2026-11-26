"""Equipment ledger endpoints (public list for the query page, full management for admins)."""
from __future__ import annotations

import csv
import io
from types import SimpleNamespace

from fastapi import APIRouter, FastAPI, File, HTTPException, Request, UploadFile
from pydantic import BaseModel

from .equipment import Equipment, EquipmentError


class DeviceIn(BaseModel):
    tag: str
    name: str = ""
    series: str = ""
    brand: str = ""
    power_kw: float | None = None
    location: str = ""
    notes: str = ""
    interval_days: int | None = None


class MaintIn(BaseModel):
    note: str = ""
    ts: int | None = None


class LogIn(BaseModel):
    code: str = ""
    cause: str = ""
    remedy: str = ""
    reporter: str = ""
    ts: int | None = None


def visible(rec: dict, store) -> bool:
    """A history line made from a recorded case counts only once the admin approved that case."""
    cid = rec.get("case_id")
    if not cid:
        return True
    try:
        return not store.get_entry(cid).get("pending")
    except KeyError:
        return False  # the case was rejected / deleted


def recent_visible(equip: Equipment, store, dev_id: str, n: int = 5) -> list[dict]:
    return [r for r in equip.history(dev_id) if visible(r, store)][:n]


def device_card(equip: Equipment, store, dev: dict, now: float | None = None) -> dict:
    """What anyone may see on a device's home page: the basics, service status, recent approved faults, codes that keep coming back.
    The free-text notes of the ledger stay private."""
    import time as _time

    now = now or _time.time()
    maint = None
    info = Equipment.due_info(dev, now)
    if info:
        maint = {"interval_days": int(dev.get("interval_days") or 0), "last": int(dev.get("last_maint") or 0), "next": info["next"], "days_left": info["days_left"]}
    rows = [r for r in equip.history(dev["id"]) if visible(r, store)]
    recent = [{"ts": r["ts"], "code": r["code"], "cause": r["cause"][:100], "remedy": r["remedy"][:160]} for r in rows[:5]]
    counts: dict[str, int] = {}
    for r in rows:
        if r["code"] and r["ts"] >= now - 90 * 86400:
            counts[r["code"].upper()] = counts.get(r["code"].upper(), 0) + 1
    repeats = [{"code": c, "n": n} for c, n in sorted(counts.items(), key=lambda x: -x[1]) if n >= 2][:3]
    return {"id": dev["id"], "tag": dev["tag"], "name": dev["name"], "series": dev["series"], "brand": dev["brand"], "power_kw": dev["power_kw"],
            "location": dev["location"], "maintenance": maint, "recent": recent, "repeats": repeats, "faults_total": len(rows)}


def install(app: FastAPI, admin: APIRouter, equip: Equipment, ctx: SimpleNamespace) -> None:
    """ctx: kb, store, note(request, text), refresh()"""

    @app.get("/api/equipment")
    def public_list() -> list[dict]:
        return [{"id": d["id"], "tag": d["tag"], "name": d["name"], "series": d["series"], "location": d["location"]} for d in equip.list()]

    def _series(data: dict) -> dict:
        if str(data.get("series", "")).strip():
            data["series"] = ctx.kb.canonical_series(data["series"])
        return data

    @admin.get("/equipment")
    def list_devices() -> list[dict]:
        last: dict[str, dict] = {}
        counts: dict[str, int] = {}
        for r in equip.history():
            counts[r["eq"]] = counts.get(r["eq"], 0) + 1
            last.setdefault(r["eq"], r)
        return [{**d, "faults": counts.get(d["id"], 0), "last": last.get(d["id"]), "due": equip.due_info(d)} for d in equip.list()]

    @admin.get("/equipment/due")
    def due_devices(ahead: int = 7) -> list[dict]:
        return equip.due(max(0, min(ahead, 365)))

    @admin.post("/equipment/{dev_id}/maintain")
    def maintain(dev_id: str, body: MaintIn, request: Request) -> dict:
        try:
            d = equip.maintain(dev_id, body.ts, body.note)
        except KeyError:
            raise HTTPException(404, "设备不存在")
        ctx.note(request, f"登记保养 {d['tag']}")
        return {**d, "due": equip.due_info(d)}

    @admin.post("/equipment")
    def add_device(body: DeviceIn, request: Request) -> dict:
        try:
            d = equip.add(_series(body.model_dump()))
        except EquipmentError as exc:
            raise HTTPException(400, str(exc))
        ctx.note(request, f"新增设备 {d['tag']}")
        return d

    @admin.put("/equipment/{dev_id}")
    def update_device(dev_id: str, body: DeviceIn, request: Request) -> dict:
        try:
            d = equip.update(dev_id, _series(body.model_dump()))
        except EquipmentError as exc:
            raise HTTPException(400, str(exc))
        except KeyError:
            raise HTTPException(404, "设备不存在")
        ctx.note(request, f"修改设备 {d['tag']}")
        return d

    @admin.delete("/equipment/{dev_id}")
    def delete_device(dev_id: str, request: Request) -> dict:
        try:
            d = equip.delete(dev_id)
        except KeyError:
            raise HTTPException(404, "设备不存在")
        ctx.note(request, f"删除设备 {d['tag']}（含其历史故障记录）")
        return {"ok": True}

    @admin.get("/equipment/{dev_id}/history")
    def history(dev_id: str) -> list[dict]:
        try:
            equip.get(dev_id)
        except KeyError:
            raise HTTPException(404, "设备不存在")
        return [{**r, "pending": not visible(r, ctx.store)} for r in equip.history(dev_id)][:200]

    @admin.post("/equipment/{dev_id}/history")
    def add_history(dev_id: str, body: LogIn, request: Request) -> dict:
        try:
            r = equip.log_add(dev_id, body.model_dump(exclude_none=True))
        except EquipmentError as exc:
            raise HTTPException(400, str(exc))
        except KeyError:
            raise HTTPException(404, "设备不存在")
        ctx.note(request, f"补记故障 {r['code'] or r['cause'][:20]}")
        if getattr(ctx, "fault_logged", None):
            ctx.fault_logged(dev_id, r)
        return r

    @admin.delete("/equipment/history/{rec_id}")
    def delete_history(rec_id: str, request: Request) -> dict:
        if not equip.log_delete(rec_id):
            raise HTTPException(404, "记录不存在")
        ctx.note(request, "删除一条设备故障记录")
        return {"ok": True}

    @admin.post("/equipment/import-csv")
    async def import_devices(request: Request, file: UploadFile = File(...)) -> dict:
        raw = await file.read()
        if len(raw) > 2 * 1024 * 1024:
            raise HTTPException(413, "CSV 文件太大")
        for enc in ("utf-8-sig", "gb18030"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise HTTPException(400, "无法识别文件编码，请另存为 CSV UTF-8")
        rows = list(csv.reader(io.StringIO(text)))
        names = {"tag": ("位号", "设备位号", "tag"), "name": ("名称", "设备名称", "name"), "series": ("系列", "型号", "series"), "brand": ("品牌", "brand"),
                 "power_kw": ("功率", "功率kw", "功率(kw)", "kw"), "interval_days": ("保养周期", "保养周期天", "保养周期(天)", "interval_days"), "location": ("位置", "安装位置", "location"), "notes": ("备注", "notes")}
        head = [h.strip().lower().replace(" ", "") for h in rows[0]] if rows else []
        col = {k: head.index(n) for k, ns in names.items() for n in ns if n in head}
        if "tag" not in col:
            raise HTTPException(400, "第一行表头里需要有“位号”列（其他列：名称、系列、品牌、功率kW、位置、备注）")
        added = skipped = 0
        errors: list[str] = []
        for lineno, row in enumerate(rows[1:], 2):
            if not any(c.strip() for c in row):
                continue
            d = {k: (row[i].strip() if i < len(row) else "") for k, i in col.items()}
            try:
                equip.add(_series(d))
                added += 1
            except EquipmentError as exc:
                if "已经存在" in str(exc):
                    skipped += 1
                else:
                    errors.append(f"第 {lineno} 行：{exc}")
        ctx.note(request, f"导入设备 {file.filename}：新增 {added}，已存在 {skipped}，出错 {len(errors)}")
        return {"added": added, "skipped": skipped, "errors": errors[:10]}
