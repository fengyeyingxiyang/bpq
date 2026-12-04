"""Extra accounts besides the ADMIN_TOKEN ones, each with the permissions the admin ticked.

The admin creates an account in the admin page and gets its token once; only a hash of the token is stored
(local/accounts.json, which is kept out of backups and kept when a backup is restored).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path

# permission id -> label shown in the admin page
PERMS = {
    "approve_cases": "审核现场案例（通过 / 退回 / 修改措辞）",
    "edit_entries": "维护故障条目、系列和品牌、Excel 导入",
    "manuals": "资料与提取审核（上传、提取、采用、清除）",
    "equipment": "设备台账与设备图纸（增删改设备、补记故障、上传图纸）",
    "knowledge": "编辑改造方案模板和排查经验库",
    "settings": "系统设置（首页访问限制、网站标题、大模型、通知）",
    "backup": "下载 / 恢复备份、撤销清除",
    "audit": "查看操作记录",
}
UNDO_PERMS = ("backup", "manuals", "edit_entries", "approve_cases")  # whoever may delete something may also take it back
MAX_ACCOUNTS = 50


class AccountError(ValueError):
    pass


def required(method: str, path: str, entry_is_case: bool = False):
    """Which permission a request needs: None = any logged-in account, '*' = admin only, else a tuple (any one will do).

    `path` is the part after /api/admin.
    """
    p = "/" + path.strip("/")
    first = p.split("/")[1] if p.count("/") >= 1 else ""
    if first == "accounts":
        return "*"
    if method in ("GET", "HEAD"):
        if p == "/export" or p.startswith("/backups"):
            return ("backup",)
        if p in ("/llm", "/notify", "/site/access"):
            return ("settings",)
        if p == "/audit":
            return ("audit",)
        if p == "/undo":
            return UNDO_PERMS
        return None
    if p == "/search-test":
        return None
    if first == "entries":
        if p.endswith("/approve"):
            return ("approve_cases",)
        if p.count("/") == 2 and p not in ("/entries/import-csv", "/entries/purge-auto") and method in ("PUT", "DELETE"):
            return ("approve_cases", "edit_entries") if entry_is_case else ("edit_entries",)
        return ("edit_entries",)
    if first in ("series", "usage"):
        return ("edit_entries",)
    if first in ("docs", "candidates", "import-url", "scan-inbox", "import-jobs"):
        return ("manuals",)
    if first in ("equipment", "drawings"):
        return ("equipment",)
    if first in ("plans", "expert", "flows"):
        return ("knowledge",)
    if first in ("llm", "notify", "site", "reload"):
        return ("settings",)
    if first in ("restore", "backups"):
        return ("backup",)
    if first == "undo":
        return UNDO_PERMS
    return "*"


def allowed(perms: set[str], need) -> bool:
    if need is None or "*" in perms:
        return True
    if need == "*":
        return False
    return any(n in perms for n in need)


def missing_text(need) -> str:
    if need == "*":
        return "没有权限：这一项只有管理员令牌可以操作"
    return "没有权限：需要「" + "」或「".join(PERMS[n].split("（")[0] for n in need) + "」权限"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Accounts:
    def __init__(self, root: str | Path):
        self.path = Path(root) / "accounts.json"
        self._lock = threading.Lock()
        self._items: list[dict] = self._read()

    def _read(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._items, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    def reload(self) -> None:
        with self._lock:
            self._items = self._read()

    @staticmethod
    def _perms(perms) -> list[str]:
        bad = [p for p in (perms or []) if p not in PERMS]
        if bad:
            raise AccountError(f"未知的权限：{bad[0]}")
        return [p for p in PERMS if p in (perms or [])]  # canonical order, no duplicates

    @staticmethod
    def _name(name: str) -> str:
        name = " ".join(str(name or "").split())[:20]
        if not name:
            raise AccountError("请填写账户名称（如：张三）")
        return name

    @staticmethod
    def _view(a: dict) -> dict:
        return {k: a.get(k) for k in ("id", "name", "perms", "enabled", "created", "last_used")}

    def list(self) -> list[dict]:
        with self._lock:
            return [self._view(a) for a in self._items]

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def _taken(self, name: str, skip: str = "") -> bool:
        return any(a["name"].lower() == name.lower() and a["id"] != skip for a in self._items)

    def add(self, name: str, perms, reserved: set[str] = frozenset()) -> tuple[dict, str]:
        name, perms = self._name(name), self._perms(perms)
        with self._lock:
            if len(self._items) >= MAX_ACCOUNTS:
                raise AccountError("账户数量已达上限")
            if self._taken(name) or name.lower() in {r.lower() for r in reserved}:
                raise AccountError(f"账户名「{name}」已被使用")
            token = secrets.token_urlsafe(18)
            acct = {"id": uuid.uuid4().hex[:8], "name": name, "perms": perms, "enabled": True, "hash": _hash(token), "created": int(time.time()), "last_used": 0}
            self._items.append(acct)
            self._save()
            return self._view(acct), token

    def update(self, acct_id: str, name: str | None, perms, enabled: bool | None, reserved: set[str] = frozenset()) -> dict:
        with self._lock:
            for a in self._items:
                if a["id"] == acct_id:
                    if name is not None:
                        n = self._name(name)
                        if self._taken(n, acct_id) or n.lower() in {r.lower() for r in reserved}:
                            raise AccountError(f"账户名「{n}」已被使用")
                        a["name"] = n
                    if perms is not None:
                        a["perms"] = self._perms(perms)
                    if enabled is not None:
                        a["enabled"] = bool(enabled)
                    self._save()
                    return self._view(a)
        raise KeyError(acct_id)

    def reset_token(self, acct_id: str) -> str:
        with self._lock:
            for a in self._items:
                if a["id"] == acct_id:
                    token = secrets.token_urlsafe(18)
                    a["hash"] = _hash(token)
                    self._save()
                    return token
        raise KeyError(acct_id)

    def delete(self, acct_id: str) -> dict:
        with self._lock:
            for a in self._items:
                if a["id"] == acct_id:
                    self._items = [x for x in self._items if x["id"] != acct_id]
                    self._save()
                    return self._view(a)
        raise KeyError(acct_id)

    def verify(self, token: str) -> dict | None:
        """The account this token belongs to (also a disabled one: the caller says why it is refused), else None."""
        if not token:
            return None
        h, hit = _hash(token), None
        with self._lock:
            for a in self._items:  # compare with every account so the time taken does not tell which one matched
                if hmac.compare_digest(h, a["hash"]) and hit is None:
                    hit = a
            if hit and time.time() - hit.get("last_used", 0) > 300:
                hit["last_used"] = int(time.time())
                try:
                    self._save()
                except OSError:
                    pass
            return self._view(hit) if hit else None
