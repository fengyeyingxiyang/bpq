"""Equipment ledger: each drive on site (tag, model, location) and its fault history."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

from .kb import norm

MAX_DEVICES = 1000
MAX_LOG = 20000


class EquipmentError(ValueError):
    pass


class Equipment:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._devices: list[dict] = self._read("equipment.json")
        self._log: list[dict] = self._read("equipment_log.json")

    # ------------------------------------------------------------- storage
    def _read(self, name: str) -> list[dict]:
        try:
            data = json.loads((self.root / name).read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _write(self, name: str, data: list[dict]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / (name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.root / name)

    def reload(self) -> None:
        with self._lock:
            self._devices = self._read("equipment.json")
            self._log = self._read("equipment_log.json")

    # ------------------------------------------------------------- devices
    @staticmethod
    def _clean(data: dict) -> dict:
        def s(k: str, n: int) -> str:
            return str(data.get(k, "") or "").strip()[:n]

        try:
            power = float(data.get("power_kw") or 0)
        except (TypeError, ValueError):
            power = 0.0
        try:
            interval = int(float(data.get("interval_days") or 0))
        except (TypeError, ValueError):
            interval = 0
        out = {"interval_days": max(0, min(interval, 3650)), "tag": s("tag", 40), "name": s("name", 80), "series": s("series", 40), "brand": s("brand", 40),
               "power_kw": max(0.0, min(power, 100000.0)), "location": s("location", 80), "notes": s("notes", 1000)}
        if not out["tag"]:
            raise EquipmentError("请填写设备位号")
        return out

    def list(self) -> list[dict]:
        with self._lock:
            return sorted((dict(d) for d in self._devices), key=lambda d: norm(d["tag"]))

    def get(self, dev_id: str) -> dict:
        with self._lock:
            for d in self._devices:
                if d["id"] == dev_id:
                    return dict(d)
        raise KeyError(dev_id)

    def _dup(self, tag: str, skip: str = "") -> bool:
        return any(norm(d["tag"]) == norm(tag) and d["id"] != skip for d in self._devices)

    def add(self, data: dict) -> dict:
        clean = self._clean(data)
        with self._lock:
            if len(self._devices) >= MAX_DEVICES:
                raise EquipmentError("设备数量已达上限")
            if self._dup(clean["tag"]):
                raise EquipmentError(f"位号 {clean['tag']} 已经存在")
            dev = {"id": uuid.uuid4().hex[:8], **clean, "created": int(time.time())}
            self._devices.append(dev)
            self._write("equipment.json", self._devices)
            return dict(dev)

    def update(self, dev_id: str, data: dict) -> dict:
        clean = self._clean(data)
        with self._lock:
            for d in self._devices:
                if d["id"] == dev_id:
                    if self._dup(clean["tag"], dev_id):
                        raise EquipmentError(f"位号 {clean['tag']} 已经存在")
                    d.update(clean)
                    d["updated"] = int(time.time())
                    self._write("equipment.json", self._devices)
                    return dict(d)
        raise KeyError(dev_id)

    def delete(self, dev_id: str) -> dict:
        with self._lock:
            for d in self._devices:
                if d["id"] == dev_id:
                    self._devices = [x for x in self._devices if x["id"] != dev_id]
                    self._log = [r for r in self._log if r["eq"] != dev_id]
                    self._write("equipment.json", self._devices)
                    self._write("equipment_log.json", self._log)
                    return dict(d)
        raise KeyError(dev_id)

    def rename_series(self, src: str, dst: str) -> int:
        with self._lock:
            n = 0
            for d in self._devices:
                if d.get("series") == src:
                    d["series"] = dst
                    n += 1
            if n:
                self._write("equipment.json", self._devices)
            return n

    # ------------------------------------------------------------- history
    def log_add(self, dev_id: str, rec: dict) -> dict:
        def s(k: str, n: int) -> str:
            return str(rec.get(k, "") or "").strip()[:n]

        row = {"id": uuid.uuid4().hex[:8], "eq": dev_id, "ts": int(rec.get("ts") or time.time()), "code": s("code", 80), "cause": s("cause", 1000),
               "remedy": s("remedy", 1500), "reporter": s("reporter", 20), "case_id": s("case_id", 20)}
        if not (row["code"] or row["cause"] or row["remedy"]):
            raise EquipmentError("请至少填写故障代码、原因或处理办法之一")
        with self._lock:
            if not any(d["id"] == dev_id for d in self._devices):
                raise KeyError(dev_id)
            self._log.append(row)
            if len(self._log) > MAX_LOG:
                self._log = self._log[-MAX_LOG:]
            self._write("equipment_log.json", self._log)
        return dict(row)

    def log_delete(self, rec_id: str) -> bool:
        with self._lock:
            keep = [r for r in self._log if r["id"] != rec_id]
            if len(keep) == len(self._log):
                return False
            self._log = keep
            self._write("equipment_log.json", self._log)
            return True

    def history(self, dev_id: str = "") -> list[dict]:
        """Newest first; every device when dev_id is empty."""
        with self._lock:
            rows = [dict(r) for r in self._log if not dev_id or r["eq"] == dev_id]
        return sorted(rows, key=lambda r: -r["ts"])

    # ------------------------------------------------------------- maintenance
    def maintain(self, dev_id: str, ts: int | None = None, note: str = "") -> dict:
        """Record that the device was serviced now (or at ts); the next due date counts from here."""
        with self._lock:
            for d in self._devices:
                if d["id"] == dev_id:
                    d["last_maint"] = int(ts or time.time())
                    d["maint_note"] = str(note or "").strip()[:200]
                    self._write("equipment.json", self._devices)
                    return dict(d)
        raise KeyError(dev_id)

    @staticmethod
    def due_info(d: dict, now: float | None = None) -> dict | None:
        """{next, days_left} for a device with a service interval, else None. Counts from the last service, or from when it was added."""
        n = int(d.get("interval_days") or 0)
        if n <= 0:
            return None
        now = now or time.time()
        base = int(d.get("last_maint") or d.get("created") or now)
        nxt = base + n * 86400
        return {"next": nxt, "days_left": int((nxt - now) // 86400)}

    def due(self, ahead_days: int = 7, now: float | None = None) -> list[dict]:
        """Devices overdue or due within ahead_days, most overdue first."""
        out = []
        for d in self.list():
            info = self.due_info(d, now)
            if info and info["days_left"] <= ahead_days:
                out.append({**d, **info})
        return sorted(out, key=lambda x: x["days_left"])

    def repeat_count(self, dev_id: str, code: str, days: int, now: float | None = None) -> int:
        """How many times this code was logged on this device in the last `days` days."""
        since = (now or time.time()) - days * 86400
        c = (code or "").strip().upper()
        if not c:
            return 0
        with self._lock:
            return sum(1 for r in self._log if r["eq"] == dev_id and r["ts"] >= since and r["code"].upper() == c)
