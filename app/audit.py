"""Audit log (who did what in the admin page) and undo snapshots for bulk deletes."""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

KEEP_SNAPSHOTS = 20
MAX_LOG_BYTES = 5_000_000


class Audit:
    """Append-only JSON-lines log in the local folder (one line per change made in the admin page)."""

    def __init__(self, root: str | Path):
        self.path = Path(root) / "audit.jsonl"
        self._lock = threading.Lock()

    def add(self, who: str, role: str, ip: str, action: str, detail: str = "", status: int = 200) -> None:
        row = {"ts": int(time.time()), "who": who, "role": role, "ip": ip, "action": action, "detail": detail[:300], "status": status}
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.is_file() and self.path.stat().st_size > MAX_LOG_BYTES:
                    self.path.replace(self.path.with_suffix(".old.jsonl"))
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass  # the log must never break the action itself

    def tail(self, limit: int = 200) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for ln in lines[-limit:]:
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
        return out[::-1]


class Snapshots:
    """What a bulk delete removed (entries and pending candidates), so '撤销上一次清除' can put it back."""

    def __init__(self, root: str | Path):
        self.dir = Path(root) / "undo"
        self._lock = threading.Lock()

    def save(self, action: str, who: str, entries: list[dict], cands: list[dict]) -> str:
        if not entries and not cands:
            return ""
        sid = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:4]}"
        data = {"id": sid, "ts": int(time.time()), "action": action, "who": who, "entries": entries, "candidates": cands}
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / f"{sid}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            for old in sorted(self.dir.glob("*.json"))[:-KEEP_SNAPSHOTS]:
                old.unlink(missing_ok=True)
        return sid

    def _files(self) -> list[Path]:
        return sorted(self.dir.glob("*.json")) if self.dir.is_dir() else []

    def list(self) -> list[dict]:
        out = []
        for p in reversed(self._files()):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({"id": d["id"], "ts": d["ts"], "action": d["action"], "who": d.get("who", ""), "entries": len(d["entries"]), "candidates": len(d["candidates"])})
        return out

    def take(self, sid: str = "") -> dict | None:
        """The newest snapshot (or the given one); it is removed once taken."""
        with self._lock:
            for p in reversed(self._files()):
                if sid and p.stem != sid:
                    continue
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    p.unlink(missing_ok=True)
                    continue
                p.unlink(missing_ok=True)
                return d
        return None
