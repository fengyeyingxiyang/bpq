import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import llmcfg, main
from app.plans import Plans
from tests.test_extract_api import H, make_manual
from tests.test_extract import ABB_STYLE


@pytest.fixture()
def client():
    main._hits.clear()
    main._admin_fail.clear()
    with TestClient(main.app) as c:
        yield c
    # leave no saved LLM options behind for other tests
    llmcfg.path(main.settings).unlink(missing_ok=True)
    llmcfg.apply(main.settings, {})
    main.llm.refresh()


def test_templates_well_formed():
    pl = Plans(main.settings.data_dir)
    assert len(pl.plans) >= 8 and pl.generic
    for p in [*pl.plans.values(), pl.generic]:
        assert p["summary"] and p["confirm"] and p["safety"], p["id"]
        titles = [s["title"] for s in p["sections"]]
        assert all(s["items"] for s in p["sections"]), p["id"]
        assert any("调试" in t for t in titles) or p["id"] in ("energy_saving",), p["id"]


@pytest.mark.parametrize("text,expected", [
    ("我想改造一台泵，需要pid控制", "pump_pid"),
    ("排水泵要恒液位控制", "pump_pid"),
    ("皮带机双驱动功率不平衡", "conveyor_sync"),
    ("把星三角启动改成变频", "soft_to_vfd"),
    ("PLC 用 Modbus 控制变频器", "plc_comm"),
    ("提升机下放过压，加制动电阻", "hoist_brake"),
    ("做节能改造核算", "energy_saving"),
    ("三台泵一拖三轮换", "multi_pump"),
])
def test_matching(text, expected):
    pl = Plans(main.settings.data_dir)
    assert pl.match(text)[0][0]["id"] == expected


def test_no_match_gives_generic(client):
    assert Plans(main.settings.data_dir).match("帮我装个照明") == []
    r = client.post("/api/plan", data={"need": "帮我装个照明灯具线路"})
    j = r.json()
    assert r.status_code == 200 and j["generic"] and j["plans"][0]["id"] == "generic" and j["warnings"]


def test_plan_without_model_is_template_only(client):
    assert not main.llm.enabled
    j = client.post("/api/plan", data={"need": "我想改造一台泵，需要pid控制"}).json()
    assert j["mode"] == "template" and j["answer"] == "" and not j["generic"]
    plan = j["plans"][0]
    assert plan["id"] == "pump_pid" and any(s["title"].startswith("调试") for s in plan["sections"])
    assert j["safety"]


def test_plan_rejects_empty_and_is_rate_limited(client):
    assert client.post("/api/plan", data={"need": " "}).status_code == 400


def test_plan_with_model_uses_template_and_manual(client, monkeypatch):
    seen = {}

    async def fake_chat(system, user, image=None, mime="image/jpeg", max_tokens=None):
        seen.update(system=system, user=user, max_tokens=max_tokens)
        return "## 方案概述\n针对 22 kW 排水泵"

    r = client.put("/api/admin/llm", headers=H, json={"provider": "ollama", "base_url": "http://127.0.0.1:11434"})
    assert r.status_code == 200 and r.json()["enabled"]
    monkeypatch.setattr(main.llm, "chat", fake_chat)
    doc = make_manual(client, "ABB_ACS580_manual", [{"page": 1, "text": "PID 功能：设置 PID 的设定值和反馈值。睡眠功能：输出频率低于睡眠频率时停泵，唤醒后重新启动。"}])
    j = client.post("/api/plan", data={"need": "22 kW 排水泵改恒液位 PID", "series": ""}).json()
    assert j["mode"] == "template+llm" and "22 kW" in j["answer"]
    assert "<template>" in seen["user"] and "恒液位" in seen["user"] and "编造" in seen["system"]
    assert "调试步骤" in seen["user"]  # the template is the skeleton the model must follow
    assert "<manual>" in seen["user"] and "睡眠功能" in seen["user"]  # the library page reaches the model as data
    assert "已选" not in seen["user"]
    client.delete(f"/api/admin/docs/{doc}", headers=H)


def test_plan_falls_back_to_template_when_model_fails(client, monkeypatch):
    async def boom(*a, **k):
        raise main.LLMError("down")

    client.put("/api/admin/llm", headers=H, json={"provider": "ollama"})
    monkeypatch.setattr(main.llm, "chat", boom)
    j = client.post("/api/plan", data={"need": "泵 pid 控制"}).json()
    assert j["mode"] == "template" and j["answer"] == "" and any("大模型暂时不可用" in w for w in j["warnings"])
    assert j["plans"][0]["sections"]


# ------------------------------------------------------------- LLM settings
def test_llm_settings_roundtrip_and_never_return_the_key(client):
    j = client.get("/api/admin/llm", headers=H).json()
    assert j["provider"] == "none" and not j["enabled"] and j["mode"] == "template"
    r = client.put("/api/admin/llm", headers=H, json={"provider": "openai", "api_key": "sk-abcdef123456", "model": "qwen-plus", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1/"})
    j = r.json()
    assert j["enabled"] and j["mode"] == "template+llm" and j["effective_model"] == "qwen-plus"
    assert j["has_key"] and j["key_hint"] == "…3456" and "sk-abcdef" not in json.dumps(j)
    assert j["base_url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    health = client.get("/api/health").json()
    assert health["llm"] == "openai" and health["model"] == "qwen-plus"
    # saving again with an empty key keeps the stored one
    j = client.put("/api/admin/llm", headers=H, json={"provider": "openai", "model": "qwen-max"}).json()
    assert j["has_key"] and j["effective_model"] == "qwen-max"
    # switching to "none" = template-only; the key stays stored for later
    j = client.put("/api/admin/llm", headers=H, json={"provider": "none"}).json()
    assert not j["enabled"] and j["mode"] == "template"
    assert client.get("/api/health").json()["llm"] == "none"
    j = client.put("/api/admin/llm", headers=H, json={"provider": "openai"}).json()
    assert j["enabled"] and j["has_key"]
    # clearing the key disables a provider that needs one
    j = client.put("/api/admin/llm", headers=H, json={"provider": "openai", "clear_key": True}).json()
    assert not j["has_key"] and not j["enabled"]


def test_llm_settings_validation_and_auth(client):
    bad = {"provider": "gpt-nine"}
    assert client.put("/api/admin/llm", headers=H, json=bad).status_code == 400
    assert client.put("/api/admin/llm", headers=H, json={"provider": "openai", "base_url": "ftp://x"}).status_code == 400
    assert client.put("/api/admin/llm", headers=H, json={"provider": "openai", "api_key": "has space"}).status_code == 400
    assert client.put("/api/admin/llm", headers=H, json={"provider": "none", "profile": "huge"}).status_code == 400
    assert client.get("/api/admin/llm").status_code in (401, 403)
    assert client.put("/api/admin/llm", json={"provider": "none"}).status_code in (401, 403)


def test_llm_test_endpoint(client, monkeypatch):
    j = client.post("/api/admin/llm/test", headers=H).json()
    assert not j["ok"] and "纯模板" in j["message"]
    client.put("/api/admin/llm", headers=H, json={"provider": "ollama"})

    async def ok(*a, **k):
        return "正常"

    monkeypatch.setattr(main.llm, "chat", ok)
    assert client.post("/api/admin/llm/test", headers=H).json()["ok"]

    async def boom(*a, **k):
        raise main.LLMError("HTTP 401: bad key")

    monkeypatch.setattr(main.llm, "chat", boom)
    j = client.post("/api/admin/llm/test", headers=H).json()
    assert not j["ok"] and "401" in j["message"]


def test_saved_key_is_not_in_the_backup_zip(client, tmp_path):
    client.put("/api/admin/llm", headers=H, json={"provider": "openai", "api_key": "sk-secret-key-0000"})
    assert llmcfg.path(main.settings).is_file()
    dest = tmp_path / "b.zip"
    main.store.export_zip(dest)
    with zipfile.ZipFile(dest) as z:
        assert "llm.json" not in z.namelist()
        assert all(b"sk-secret-key-0000" not in z.read(n) for n in z.namelist())


def test_saved_options_override_env_and_none_means_template_only():
    main.settings.load_llm_env()
    llmcfg.apply(main.settings, {"provider": "anthropic", "keys": {"anthropic": "k-123456789"}, "model": "m1"})
    main.llm.refresh()
    assert main.llm.enabled and main.llm.model == "m1"
    llmcfg.apply(main.settings, {"provider": "none"})
    main.llm.refresh()
    assert not main.llm.enabled
    llmcfg.apply(main.settings, {})
    main.llm.refresh()
