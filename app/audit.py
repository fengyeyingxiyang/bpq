"""Audit log (who did what in the admin page) and undo snapshots for bulk deletes."""
from __future__ import annotations

import json
import os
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


class Events:
    """One line per query / recorded case (time, code, series, equipment), the raw material for the statistics page."""

    MAX_BYTES = 8_000_000

    def __init__(self, root: str | Path):
        self.path = Path(root) / "events.jsonl"
        self._lock = threading.Lock()

    def add(self, kind: str, code: str = "", series: str = "", eq: str = "", found: bool = True) -> None:
        row = {"ts": int(time.time()), "k": kind, "code": code[:30], "series": series[:40], "eq": eq[:40], "ok": bool(found)}
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.is_file() and self.path.stat().st_size > self.MAX_BYTES:
                    self.path.replace(self.path.with_suffix(".old.jsonl"))
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def read(self, since: int = 0) -> list[dict]:
        rows: list[dict] = []
        for p in (self.path.with_suffix(".old.jsonl"), self.path):
            try:
                lines = p.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for ln in lines:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("ts", 0) >= since:
                    rows.append(r)
        return rows


class Usage:
    """What people looked up: codes that found nothing (the admin can fill those gaps) and how often each code is asked."""

    MAX_MISSES = 300

    def __init__(self, root: str | Path):
        self.path = Path(root) / "usage.json"
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def record(self, codes: list[str], series: str, text: str, found: bool) -> int:
        """Returns how many times this same unanswered query has now been asked (0 when it was answered)."""
        codes = [c[:20] for c in codes][:3]
        text = " ".join((text or "").split())[:80]
        if not codes and not text:
            return 0
        count = 0
        with self._lock:
            d = self._load()
            for c in codes:
                tally = d.setdefault("codes", {})
                tally[c] = tally.get(c, 0) + 1
            if not found:
                key = f"{series}|{','.join(codes)}|{text}".lower()
                misses = d.setdefault("misses", {})
                m = misses.setdefault(key, {"series": series, "codes": codes, "text": text, "n": 0, "first": int(time.time())})
                m["n"] += 1
                count = m["n"]
                m["last"] = int(time.time())
                if len(misses) > self.MAX_MISSES:
                    for k in sorted(misses, key=lambda k: misses[k]["last"])[: len(misses) - self.MAX_MISSES]:
                        misses.pop(k)
            if len(d.get("codes", {})) > 2000:
                d["codes"] = dict(sorted(d["codes"].items(), key=lambda kv: -kv[1])[:1000])
            self._save(d)
        return count

    def report(self) -> dict:
        with self._lock:
            d = self._load()
        misses = sorted(d.get("misses", {}).items(), key=lambda kv: (-kv[1]["n"], -kv[1]["last"]))
        top = sorted(d.get("codes", {}).items(), key=lambda kv: -kv[1])[:15]
        return {"misses": [{"key": k, **v} for k, v in misses], "top": [{"code": c, "n": n} for c, n in top]}

    def dismiss(self, key: str) -> bool:
        with self._lock:
            d = self._load()
            gone = d.get("misses", {}).pop(key, None) is not None
            if gone:
                self._save(d)
            return gone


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
            tmp = self.dir / f"{sid}.json.tmp"  # written whole, then renamed: a crash never leaves a half snapshot
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.dir / f"{sid}.json")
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
