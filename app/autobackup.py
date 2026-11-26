"""Automatic backups: one zip a day (and one before the first start of a new program version) in local/_backups/.

Backups older than the keep-days setting (default 30) are deleted, oldest first; the newest one is always kept.
The files are the same zip as 下载备份 (no API keys), so any of them can be used with 从备份恢复.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger("autobackup")

NAME = re.compile(r"^(auto|upgrade)-(\d{8}-\d{4,6})\.zip$")
DEFAULTS = {"enabled": True, "days": 30}
MIN_DAYS, MAX_DAYS = 7, 365
_STAMP = "%Y%m%d-%H%M%S"


class BackupError(RuntimeError):
    """Message is safe to show."""


class AutoBackup:
    def __init__(self, store, version: str = "dev") -> None:
        self.store = store
        self.version = version
        self.dir = Path(store.root) / "_backups"
        self._lock = threading.Lock()

    # ------------------------------------------------------------ settings
    def config(self) -> dict:
        cfg = dict(DEFAULTS)
        try:
            raw = json.loads((self.dir / "auto.json").read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg["enabled"] = bool(raw.get("enabled", True))
                cfg["days"] = max(MIN_DAYS, min(MAX_DAYS, int(raw.get("days", 30))))
        except (OSError, ValueError, TypeError):
            pass
        return cfg

    def set_config(self, enabled: bool | None = None, days: int | None = None) -> dict:
        cfg = self.config()
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if days is not None:
            if not MIN_DAYS <= int(days) <= MAX_DAYS:
                raise BackupError(f"保留天数请填 {MIN_DAYS}～{MAX_DAYS}")
            cfg["days"] = int(days)
        self._write(self.dir / "auto.json", json.dumps(cfg))
        return cfg

    def _write(self, path: Path, text: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    # ------------------------------------------------------------ files
    @staticmethod
    def _when(name: str) -> datetime | None:
        m = NAME.match(name)
        if not m:
            return None
        s = m.group(2)
        try:
            return datetime.strptime(s if len(s) == 15 else s + "00", _STAMP)
        except ValueError:
            return None

    def list(self) -> list[dict]:
        """Newest first."""
        out = []
        for p in self.dir.glob("*.zip") if self.dir.is_dir() else []:
            when = self._when(p.name)
            if when is None:
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            out.append({"name": p.name, "kind": NAME.match(p.name).group(1), "size": size, "time": when.strftime("%Y-%m-%d %H:%M"), "_t": when})
        out.sort(key=lambda r: r["_t"], reverse=True)
        for r in out:
            del r["_t"]
        return out

    def path(self, name: str) -> Path:
        if not NAME.match(name) or not (self.dir / name).is_file():
            raise KeyError(name)
        return self.dir / name

    def _source_bytes(self) -> int:
        total = 0
        for p in Path(self.store.root).rglob("*"):
            if p.is_file() and p.relative_to(self.store.root).parts[0] not in ("_backups", "undo"):
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    # ------------------------------------------------------------ actions
    def run(self, kind: str = "auto", now: datetime | None = None) -> dict:
        """Write one backup zip now. Raises BackupError when the disk is nearly full."""
        now = now or datetime.now()
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            need = self._source_bytes() + 50 * 1024 * 1024
            free = shutil.disk_usage(self.dir).free
            if free < need:
                raise BackupError(f"磁盘空间不足（可用 {free // 1048576}MB，需要约 {need // 1048576}MB），没有备份")
            name = f"{kind}-{now.strftime(_STAMP)}.zip"
            final = self.dir / name
            tmp = self.dir / (name + ".tmp")
            try:
                self.store.export_zip(tmp)
                os.replace(tmp, final)
            finally:
                tmp.unlink(missing_ok=True)
            return {"name": name, "kind": kind, "size": final.stat().st_size}

    def prune(self, now: datetime | None = None) -> list[str]:
        """Delete backups older than the keep-days setting, oldest first. The newest backup always stays."""
        now = now or datetime.now()
        limit = now - timedelta(days=self.config()["days"])
        files = sorted(self.list(), key=lambda r: r["time"])  # oldest first
        gone = []
        for r in files[:-1]:  # never the newest
            if self._when(r["name"]) < limit:
                try:
                    (self.dir / r["name"]).unlink()
                    gone.append(r["name"])
                except OSError as exc:
                    log.warning("cannot delete old backup %s: %s", r["name"], exc)
        return gone

    def _has_today(self, now: datetime) -> bool:
        day = now.strftime("%Y%m%d")
        return any(r["kind"] == "auto" and r["name"].startswith(f"auto-{day}") for r in self.list())

    def tick(self, now: datetime | None = None) -> dict:
        """What the background loop does each hour: backup before an upgrade, the daily backup, clean-up."""
        now = now or datetime.now()
        res: dict = {"made": [], "deleted": []}
        cfg = self.config()
        marker = self.dir / ".version"
        try:
            last = marker.read_text(encoding="utf-8").strip()
        except OSError:
            last = ""
        if cfg["enabled"] and last and last != self.version and self.store_has_data():
            try:
                res["made"].append(self.run("upgrade", now)["name"])
            except BackupError as exc:
                log.warning("upgrade backup skipped: %s", exc)
        if last != self.version:
            self._write(marker, self.version)
        if cfg["enabled"] and not self._has_today(now) and self.store_has_data():
            try:
                res["made"].append(self.run("auto", now + timedelta(seconds=len(res["made"])))["name"])
            except BackupError as exc:
                log.warning("daily backup skipped: %s", exc)
        res["deleted"] = self.prune(now)
        return res

    def store_has_data(self) -> bool:
        """No point in zipping an empty install."""
        return any(p.is_file() and p.relative_to(self.store.root).parts[0] not in ("_backups", "undo") for p in Path(self.store.root).rglob("*"))
