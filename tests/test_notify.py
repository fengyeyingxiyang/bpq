import io
import time
import zipfile
from pathlib import Path

import pytest

from app import main, notify
from tests.test_extract_api import H, client  # noqa: F401

WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdef123456"


@pytest.fixture(autouse=True)
def _clean():
    (Path(main.settings.local_dir) / "notify.json").unlink(missing_ok=True)
    main.notifier._last.clear()
    for n in ("equipment.json", "equipment_log.json"):
        (Path(main.settings.local_dir) / n).unlink(missing_ok=True)
    main.equip.reload()


def test_settings_validation_and_secret_masking(client):
    bad = client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": "http://qyapi.weixin.qq.com/x"}})
    assert bad.status_code == 400
    assert client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": "https://evil.example.com/cgi-bin/webhook/send?key=1"}}).status_code == 400
    assert client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True}}).status_code == 400  # enabled without url
    assert client.put("/api/admin/notify", headers=H, json={"smtp": {"enabled": True, "host": "smtp.x.com", "to": "nobody"}}).status_code == 400
    ok = client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": WECOM},
                    "smtp": {"enabled": True, "host": "smtp.x.com", "port": 465, "security": "ssl", "user": "a@x.com", "password": "s3cret", "to": "b@x.com; c@x.com"}})
    assert ok.status_code == 200
    v = ok.json()
    assert v["wecom"]["url"] == "" and v["wecom"]["url_hint"].endswith("123456") and v["smtp"]["password"] == "" and v["smtp"]["has_password"] is True
    assert "s3cret" not in ok.text and "abcdef" not in ok.text
    # blank secrets keep the stored ones
    client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": ""}, "smtp": {"enabled": True, "host": "smtp.x.com", "to": "b@x.com", "password": ""}})
    saved = main.notifier.load()
    assert saved["wecom"]["url"] == WECOM and saved["smtp"]["password"] == "s3cret"


def test_viewer_cannot_read_notify_and_backup_excludes_it(client, monkeypatch):
    client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": WECOM}})
    monkeypatch.setattr(main.settings, "_extra_tokens", [("小王", "look", "viewer")])
    assert client.get("/api/admin/notify", headers={"Authorization": "Bearer look"}).status_code == 403
    names = zipfile.ZipFile(io.BytesIO(client.get("/api/admin/export", headers=H).content)).namelist()
    assert "notify.json" not in names and "llm.json" not in names


def test_wecom_and_smtp_sending(client, monkeypatch):
    sent = {}

    class Resp:
        status_code = 200
        headers = {"content-type": "application/json"}

        def json(self):
            return {"errcode": 0, "errmsg": "ok"}

    monkeypatch.setattr(notify.httpx, "post", lambda url, json=None, timeout=0: sent.update(url=url, body=json) or Resp())

    class FakeSMTP:
        def __init__(self, host, port, timeout=0, context=None):
            sent["smtp"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, u, p):
            sent["login"] = (u, p)

        def starttls(self, context=None):
            sent["tls"] = True

        def send_message(self, msg, from_addr=None, to_addrs=None):
            sent["mail"] = (msg["Subject"], msg["To"], from_addr, to_addrs)

    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    assert client.post("/api/admin/notify/test", headers=H).status_code == 400  # nothing enabled
    client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": WECOM},
               "smtp": {"enabled": True, "host": "smtp.x.com", "port": 587, "security": "starttls", "user": "a@x.com", "password": "pw", "to": "b@x.com"}})
    r = client.post("/api/admin/notify/test", headers=H).json()["results"]
    assert r == {"企业微信": "ok", "邮件": "ok"}
    assert sent["url"] == WECOM and "测试通知" in sent["body"]["text"]["content"]
    assert sent["smtp"] == ("smtp.x.com", 587) and sent["tls"] and sent["login"] == ("a@x.com", "pw")
    assert sent["mail"][1] == "b@x.com" and sent["mail"][2] == "a@x.com"


def test_failures_are_reported_not_raised(client, monkeypatch):
    def boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(notify.httpx, "post", boom)
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", boom)
    client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": WECOM}, "smtp": {"enabled": True, "host": "h", "user": "a@x.com", "to": "b@x.com"}})
    r = client.post("/api/admin/notify/test", headers=H)
    assert r.status_code == 200
    res = r.json()["results"]
    assert res["企业微信"].startswith("发送失败") and "邮件发送失败" in res["邮件"]


def test_new_pending_case_and_repeated_miss_notify(client, monkeypatch):
    got = []
    monkeypatch.setattr(main.notifier, "send", lambda title, body: got.append((title, body)) or {"x": "ok"})
    monkeypatch.setattr(main.settings, "rate_limit_per_min", 0)
    client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": WECOM}, "events": {"new_case": True, "misses": True, "misses_threshold": 3}})

    def wait(n):
        for _ in range(40):
            if len(got) >= n:
                return
            time.sleep(0.05)

    client.post("/api/cases", json={"series": "NTF", "code": "N1", "cause": "原因一二", "reporter": "老王"})
    wait(1)
    assert got and "待审核" in got[0][0] and "N1" in got[0][1] and "老王" in got[0][1]
    # a second case right away is throttled (one message per minute per kind)
    client.post("/api/cases", json={"series": "NTF", "code": "N2", "cause": "原因三四"})
    time.sleep(0.2)
    assert len(got) == 1
    # a code asked 3 times with no answer
    for _ in range(3):
        client.post("/api/diagnose", data={"code": "NOPE4242"})
    wait(2)
    assert len(got) == 2 and "没查到" in got[1][0] and "NOPE4242" in got[1][1]
    # switched off: nothing is sent
    client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": False}})
    main.notifier._last.clear()
    client.post("/api/cases", json={"series": "NTF", "code": "N3", "cause": "原因五六"})
    time.sleep(0.2)
    assert len(got) == 2
