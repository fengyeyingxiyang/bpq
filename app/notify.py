"""Tell the admin about things that need attention: a WeCom (企业微信) group robot and/or e-mail over SMTP.

Settings are saved from the admin page in local/notify.json. The file holds the robot key and the mail password,
so it is kept out of the backup zip (like llm.json). Sending never raises: a failure is logged and shown on "send test".
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from urllib.parse import urlparse

import httpx

log = logging.getLogger("notify")

FILE = "notify.json"
WECOM_HOSTS = {"qyapi.weixin.qq.com"}
SECURITY = ("ssl", "starttls", "none")
MIN_GAP = 60  # seconds between two messages of the same kind, so a flood of cases cannot flood the inbox


class NotifyError(ValueError):
    pass


def _defaults() -> dict:
    return {
        "wecom": {"enabled": False, "url": ""},
        "smtp": {"enabled": False, "host": "", "port": 465, "security": "ssl", "user": "", "password": "", "sender": "", "to": ""},
        "events": {"new_case": True, "misses": True, "misses_threshold": 5, "repeat": True, "repeat_n": 3, "repeat_days": 30, "maint": True, "maint_ahead": 7},
    }


class Notifier:
    def __init__(self, root: str | Path, extra_hosts: str = ""):
        self.path = Path(root) / FILE
        self.extra_hosts = {h.strip().lower() for h in extra_hosts.split(",") if h.strip()}
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ settings
    def load(self) -> dict:
        cfg = _defaults()
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        if isinstance(saved, dict):
            for sect, vals in saved.items():
                if sect in cfg and isinstance(vals, dict):
                    cfg[sect].update(vals)
        return cfg

    def save(self, update: dict) -> dict:
        """Merge the admin's form into the saved settings. A blank secret keeps the stored one."""
        cfg = self.load()
        w, m, ev = update.get("wecom") or {}, update.get("smtp") or {}, update.get("events") or {}
        cfg["wecom"]["enabled"] = bool(w.get("enabled"))
        if str(w.get("url", "")).strip():
            cfg["wecom"]["url"] = self._check_wecom(str(w["url"]).strip())
        elif w.get("clear"):
            cfg["wecom"]["url"] = ""
        if cfg["wecom"]["enabled"] and not cfg["wecom"]["url"]:
            raise NotifyError("启用企业微信通知需要填写机器人的 Webhook 地址")
        s = cfg["smtp"]
        s["enabled"] = bool(m.get("enabled"))
        for k in ("host", "user", "sender", "to"):
            if k in m:
                s[k] = str(m[k] or "").strip()[:200]
        if m.get("security") in SECURITY:
            s["security"] = m["security"]
        try:
            if m.get("port"):
                s["port"] = max(1, min(int(m["port"]), 65535))
        except (TypeError, ValueError):
            raise NotifyError("端口必须是数字")
        if str(m.get("password", "")):
            s["password"] = str(m["password"])
        elif m.get("clear_password"):
            s["password"] = ""
        if s["enabled"]:
            if not s["host"] or not self._recipients(s["to"]):
                raise NotifyError("启用邮件通知需要填写 SMTP 服务器和至少一个收件人邮箱")
        for k in ("new_case", "misses", "repeat", "maint"):
            if k in ev:
                cfg["events"][k] = bool(ev[k])
        try:
            if ev.get("misses_threshold"):
                cfg["events"]["misses_threshold"] = max(2, min(int(ev["misses_threshold"]), 1000))
        except (TypeError, ValueError):
            raise NotifyError("“没查到”的次数必须是数字")
        for k, lo, hi, label in (("repeat_n", 2, 100, "重复故障次数"), ("repeat_days", 1, 365, "重复故障天数"), ("maint_ahead", 0, 90, "保养提前提醒天数")):
            try:
                if ev.get(k) not in (None, ""):
                    cfg["events"][k] = max(lo, min(int(ev[k]), hi))
            except (TypeError, ValueError):
                raise NotifyError(f"“{label}”必须是数字")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)
        return cfg

    def view(self) -> dict:
        """What the admin page may see: never the robot key or the password themselves."""
        cfg = self.load()
        url, pw = cfg["wecom"]["url"], cfg["smtp"]["password"]
        out = json.loads(json.dumps(cfg))
        out["wecom"]["url"] = ""
        out["wecom"]["url_hint"] = ("…" + url[-6:]) if url else ""
        out["smtp"]["password"] = ""
        out["smtp"]["has_password"] = bool(pw)
        out["active"] = [n for n, on in (("企业微信", cfg["wecom"]["enabled"]), ("邮件", cfg["smtp"]["enabled"])) if on]
        return out

    def _check_wecom(self, url: str) -> str:
        u = urlparse(url)
        host = (u.hostname or "").lower()
        if u.scheme != "https" or (host not in WECOM_HOSTS and host not in self.extra_hosts) or u.username or u.password or u.port not in (None, 443):
            raise NotifyError("企业微信 Webhook 必须是 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=… 这样的地址")
        return u.geturl()

    @staticmethod
    def _recipients(text: str) -> list[str]:
        return [a for a in (x.strip() for x in str(text).replace(";", ",").replace("；", ",").replace("，", ",").split(",")) if "@" in a and " " not in a][:10]

    # ------------------------------------------------------------- sending
    def _send_wecom(self, cfg: dict, title: str, body: str) -> None:
        content = f"{title}\n{body}"
        while len(content.encode("utf-8")) > 2000:
            content = content[:-20]
        r = httpx.post(self._check_wecom(cfg["url"]), json={"msgtype": "text", "text": {"content": content}}, timeout=8)
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or data.get("errcode", 0) != 0:
            raise NotifyError(f"企业微信返回错误：{data.get('errmsg') or r.status_code}")

    def _send_mail(self, cfg: dict, title: str, body: str) -> None:
        to = self._recipients(cfg["to"])
        msg = EmailMessage()
        msg["Subject"] = " ".join(title.split())[:150]
        sender = cfg["sender"] or cfg["user"]
        if not sender or "@" not in sender:
            raise NotifyError("请填写发件人邮箱")
        msg["From"] = formataddr(("故障查询系统", sender))
        msg["To"] = ", ".join(to)
        msg.set_content(body)
        host, port, sec = cfg["host"], int(cfg["port"]), cfg["security"]
        ctx = ssl.create_default_context()
        try:
            if sec == "ssl":
                server = smtplib.SMTP_SSL(host, port, timeout=10, context=ctx)
            else:
                server = smtplib.SMTP(host, port, timeout=10)
            with server:
                if sec == "starttls":
                    server.starttls(context=ctx)
                if cfg["user"]:
                    server.login(cfg["user"], cfg["password"])
                server.send_message(msg, from_addr=sender, to_addrs=to)
        except (OSError, smtplib.SMTPException) as exc:
            raise NotifyError(f"邮件发送失败：{exc}")

    def send(self, title: str, body: str) -> dict[str, str]:
        """Send to every enabled channel; returns {channel: 'ok' | error text}. Never raises."""
        cfg, res = self.load(), {}
        for name, enabled, fn in (("企业微信", cfg["wecom"]["enabled"], lambda: self._send_wecom(cfg["wecom"], title, body)),
                                  ("邮件", cfg["smtp"]["enabled"], lambda: self._send_mail(cfg["smtp"], title, body))):
            if not enabled:
                continue
            try:
                fn()
                res[name] = "ok"
            except NotifyError as exc:
                res[name] = str(exc)
            except Exception as exc:  # a notification problem must never break the request that triggered it
                log.warning("notify %s failed: %s", name, exc)
                res[name] = f"发送失败：{type(exc).__name__}"
        return res

    def fire(self, kind: str, title: str, body: str) -> None:
        """Send in the background (at most one message per kind per minute); used from request handlers."""
        cfg = self.load()
        if not (cfg["wecom"]["enabled"] or cfg["smtp"]["enabled"]) or not cfg["events"].get(kind, True):
            return
        now = time.monotonic()
        with self._lock:
            if now - self._last.get(kind, -1e9) < MIN_GAP:
                return
            self._last[kind] = now
        threading.Thread(target=self.send, args=(title, body), daemon=True).start()
