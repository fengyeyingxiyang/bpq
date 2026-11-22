import time

import pytest

from app import main
from tests.test_extract_api import H, client  # noqa: F401
from pathlib import Path

DAY = 86400


@pytest.fixture(autouse=True)
def _clean():
    for n in ("notify.json", "equipment.json", "equipment_log.json"):
        (Path(main.settings.local_dir) / n).unlink(missing_ok=True)
    main.equip.reload()
    main.notifier._last.clear()
    main._maint_sent_day = ""
    yield


def _dev(client, **kw):
    body = {"tag": "P-1", "name": "泵", "interval_days": 30}
    body.update(kw)
    return client.post("/api/admin/equipment", headers=H, json=body).json()


def test_due_info_and_maintain(client):
    d = _dev(client)
    assert d["interval_days"] == 30
    assert main.equip.due_info(d, d["created"] + 10 * DAY)["days_left"] == 20
    assert main.equip.due(7, d["created"] + 10 * DAY) == []
    over = main.equip.due(7, d["created"] + 40 * DAY)
    assert over[0]["days_left"] == -10
    r = client.post(f"/api/admin/equipment/{d['id']}/maintain", headers=H, json={}).json()
    assert r["due"]["days_left"] in (29, 30)
    assert main.equip.due(7, time.time() + 10 * DAY) == []  # just serviced: not due for a while
    assert main.equip.due(7, time.time() + 40 * DAY)[0]["days_left"] <= -9
    assert client.post("/api/admin/equipment/nope/maintain", headers=H, json={}).status_code == 404
    assert client.get("/api/admin/equipment/due", headers=H).status_code == 200
    # no interval -> never due
    e = _dev(client, tag="P-2", interval_days=0)
    assert main.equip.due_info(e) is None


def test_maint_digest_sent_once_a_day(client, monkeypatch):
    d = _dev(client)
    sent = []
    monkeypatch.setattr(main.notifier, "send", lambda t, b: sent.append((t, b)) or {})
    client.put("/api/admin/notify", headers=H, json={"wecom": {"enabled": True, "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdef123456"}})
    later = d["created"] + 35 * DAY
    assert main.send_maint_digest(later) is True
    assert main.send_maint_digest(later) is False  # same day: no second message
    assert main.send_maint_digest(later + DAY) is True
    assert "已超期" in sent[0][1] and "P-1" in sent[0][1]


def test_repeat_alert_fires_at_threshold(client, monkeypatch):
    d = _dev(client)
    fired = []
    monkeypatch.setattr(main.notifier, "fire", lambda k, t, b: fired.append(k))
    for _ in range(4):
        client.post(f"/api/admin/equipment/{d['id']}/history", headers=H, json={"code": "OCF", "cause": "x"})
    assert fired == ["repeat"]  # exactly when the 3rd one is logged, not again on the 4th
    client.post(f"/api/admin/equipment/{d['id']}/history", headers=H, json={"code": "OHF"})
    assert fired == ["repeat"]


def test_notify_event_settings_validated(client):
    ok = client.put("/api/admin/notify", headers=H, json={"events": {"repeat_n": 5, "repeat_days": 14, "maint_ahead": 3, "repeat": False}}).json()
    assert ok["events"]["repeat_n"] == 5 and ok["events"]["repeat"] is False and ok["events"]["maint_ahead"] == 3
    assert client.put("/api/admin/notify", headers=H, json={"events": {"repeat_n": "x"}}).status_code == 400


def test_photo_falls_back_to_ocr(client, monkeypatch):
    import io

    from PIL import Image
    monkeypatch.setattr(main.llm, "_vision", False, raising=False)
    monkeypatch.setattr(type(main.llm), "can_see", property(lambda self: False))
    monkeypatch.setattr(main.ocr, "status", lambda: {"images": True, "pdf": False, "engine": "x", "chinese": True, "image_preview": True})
    monkeypatch.setattr(main.ocr, "ocr_bytes", lambda b: "故障 OCF 过电流\n")
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(buf, "JPEG")
    r = client.post("/api/diagnose", files={"image": ("p.jpg", buf.getvalue(), "image/jpeg")}).json()
    assert "OCF" in r["codes"] and r["image_reading"]["description"].startswith("（文字识别）")
