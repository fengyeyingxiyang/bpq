"""Persistent conversational diagnosis sessions and repair feedback.

Sessions are capability-based (unguessable IDs), expire automatically, and contain
only text/context - never uploaded image bytes or API credentials.
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

SESSION_TTL = 30 * 86400
MAX_SESSIONS = 1000
MAX_MESSAGES = 30
MAX_MESSAGE_CHARS = 1800
REPAIR_CLAIM_TTL = 5 * 60


class DiagnosisSessions:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.path = self.root / "diagnosis_sessions.json"
        self._lock = threading.RLock()
        self._items: dict[str, dict] = self._read()

    def _read(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass
        return {}

    def _save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._items, f, ensure_ascii=False, separators=(",", ":"))
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def _copy(item: dict) -> dict:
        return json.loads(json.dumps(item, ensure_ascii=False))

    def reload(self) -> None:
        """Reload saved sessions after restoring a local-data backup."""
        with self._lock:
            self._items = self._read()
            before = len(self._items)
            self._prune(int(time.time()))
            if len(self._items) != before:
                self._save()

    def _prune(self, now: int) -> None:
        expired = [
            sid for sid, item in self._items.items()
            if now - int(item.get("updated", item.get("created", 0))) > SESSION_TTL
        ]
        for sid in expired:
            self._items.pop(sid, None)
        if len(self._items) > MAX_SESSIONS:
            oldest = sorted(self._items, key=lambda sid: int(self._items[sid].get("updated", 0)))
            for sid in oldest[: len(self._items) - MAX_SESSIONS]:
                self._items.pop(sid, None)

    def create(self, *, code: str = "", series: str = "", equipment: str = "", initial_note: str = "") -> str:
        now = int(time.time())
        with self._lock:
            self._prune(now)
            sid = secrets.token_urlsafe(24)
            self._items[sid] = {
                "id": sid,
                "status": "active",
                "code": str(code or "").strip()[:200],
                "series": str(series or "").strip()[:40],
                "equipment": str(equipment or "").strip()[:40],
                "initial_note": str(initial_note or "").strip()[:1000],
                "codes": [],
                "messages": [],
                "created": now,
                "updated": now,
            }
            self._prune(now)  # keep the store within the cap after inserting this session
            self._save()
            return sid

    def get(self, session_id: str) -> dict | None:
        if not session_id or len(session_id) > 100:
            return None
        now = int(time.time())
        with self._lock:
            item = self._items.get(session_id)
            if not item:
                return None
            if now - int(item.get("updated", item.get("created", 0))) > SESSION_TTL:
                self._items.pop(session_id, None)
                self._save()
                return None
            # A process crash during submission must not lock the session forever.
            if (
                item.get("status") == "repairing"
                and now - int(item.get("repair_claimed_at", item.get("updated", 0))) > REPAIR_CLAIM_TTL
            ):
                self._clear_repair_claim(item)
                item["updated"] = now
                self._save()
            return self._copy(item)

    @staticmethod
    def _clear_repair_claim(item: dict) -> None:
        item["status"] = "active"
        item.pop("repair_claim_token", None)
        item.pop("repair_claimed_at", None)

    def claim_repair(self, session_id: str) -> tuple[dict, str]:
        """Exclusively reserve one active session while its verified repair result is saved."""
        now = int(time.time())
        with self._lock:
            item = self._items.get(session_id)
            if not item or now - int(item.get("updated", item.get("created", 0))) > SESSION_TTL:
                raise KeyError(session_id)
            if item.get("status") == "repairing":
                claimed_at = int(item.get("repair_claimed_at", item.get("updated", 0)))
                if now - claimed_at <= REPAIR_CLAIM_TTL:
                    raise ValueError("维修结果正在登记，请勿重复提交")
                self._clear_repair_claim(item)
            elif item.get("status") != "active":
                raise ValueError("这次诊断已经登记过维修结果")
            token = secrets.token_urlsafe(24)
            item["status"] = "repairing"
            item["repair_claim_token"] = token
            item["repair_claimed_at"] = now
            item["updated"] = now
            self._save()
            return self._copy(item), token

    def release_repair(self, session_id: str, claim_token: str) -> bool:
        """Release a reservation when saving the repair entry itself fails."""
        with self._lock:
            item = self._items.get(session_id)
            if not item or item.get("status") != "repairing":
                return False
            if not secrets.compare_digest(str(item.get("repair_claim_token", "")), str(claim_token or "")):
                return False
            self._clear_repair_claim(item)
            item["updated"] = int(time.time())
            self._save()
            return True

    def add_turn(
        self,
        session_id: str,
        user_text: str,
        assistant_text: str,
        *,
        codes: list[str] | None = None,
        series: str | None = None,
        equipment: str | None = None,
    ) -> dict:
        now = int(time.time())
        user_text = str(user_text or "").strip()[:MAX_MESSAGE_CHARS]
        assistant_text = str(assistant_text or "").strip()[:MAX_MESSAGE_CHARS]
        if not user_text or not assistant_text:
            raise ValueError("对话内容不能为空")
        with self._lock:
            item = self._items.get(session_id)
            if not item or now - int(item.get("updated", item.get("created", 0))) > SESSION_TTL:
                raise KeyError(session_id)
            if item.get("status") != "active":
                raise ValueError("这次诊断已经完成，不能继续追加对话")
            messages = list(item.get("messages") or [])
            messages.extend([
                {"role": "user", "content": user_text, "ts": now},
                {"role": "assistant", "content": assistant_text, "ts": now},
            ])
            item["messages"] = messages[-MAX_MESSAGES:]
            if codes is not None:
                item["codes"] = [str(x)[:80] for x in codes[:12]]
            if series is not None:
                item["series"] = str(series)[:40]
            if equipment is not None:
                item["equipment"] = str(equipment)[:40]
            item["updated"] = now
            self._save()
            return self._copy(item)

    def complete(self, session_id: str, repair: dict, *, claim_token: str | None = None) -> dict:
        now = int(time.time())
        with self._lock:
            item = self._items.get(session_id)
            if not item or now - int(item.get("updated", item.get("created", 0))) > SESSION_TTL:
                raise KeyError(session_id)
            if item.get("status") == "resolved":
                raise ValueError("这次诊断已经登记过维修结果")
            if claim_token is not None:
                current = str(item.get("repair_claim_token", ""))
                if item.get("status") != "repairing" or not secrets.compare_digest(current, claim_token):
                    raise ValueError("维修结果登记锁已失效，请刷新后重试")
            elif item.get("status") == "repairing":
                raise ValueError("维修结果正在登记，请勿重复提交")
            item["status"] = "resolved"
            item.pop("repair_claim_token", None)
            item.pop("repair_claimed_at", None)
            item["repair"] = self._copy(repair)
            item["updated"] = now
            self._save()
            return self._copy(item)

    def delete(self, session_id: str) -> bool:
        with self._lock:
            if session_id not in self._items:
                return False
            self._items.pop(session_id, None)
            self._save()
            return True
