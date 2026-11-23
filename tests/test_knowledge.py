import time
from pathlib import Path

import pytest

from app import flows as flows_mod
from app import main, risk
from tests.test_extract_api import H, client  # noqa: F401

DAY = 86400
GOOD = """# 测试流程
症状: 测试 坏了
安全: 先断电。
Q1: 第一问？
- 是 -> Q2
- 否 -> A1
Q2: 第二问？
- 是 -> A2
- 否 -> A1
A1: 结论一 | 做这个
A2: 结论二 | 做那个
"""


@pytest.fixture(autouse=True)
def _clean():
    for n in ("flows.json", "series_meta.json", "equipment.json", "equipment_log.json", "events.jsonl", "notify.json"):
        (Path(main.settings.local_dir) / n).unlink(missing_ok=True)
    main.flows.reload()
    main.equip.reload()
    main.kb.set_categories({})
    yield
    main.kb.set_categories({})


# ---------------------------------------------------------------- flows
def test_builtin_flows_are_valid_and_findable():
    fs = flows_mod.parse((Path("data") / "flows" / "flows.txt").read_text(encoding="utf-8"))
    assert len(fs) >= 8
    top = main.flows.search("电机发烫了")[0]
    assert top["title"] == "电机过热"
    assert main.flows.search("PLC 连不上")[0]["id"].startswith("plc-")
    assert main.flows.search("柜子有焦味")[0]["title"].startswith("配电柜")
    assert main.flows.search("完全无关的话 xyz") == []


@pytest.mark.parametrize("bad,needle", [
    ("# x\nQ1: 问？\n- 是 -> Q9\n- 否 -> A1\nA1: 结论 | 做", "不存在"),
    ("# x\nQ1: 问？\n- 是 -> A1\nA1: 结论 | 做", "至少要有 2 个选项"),
    ("# x\nQ1: 问？\n- 是 -> Q2\n- 否 -> A1\nQ2: 再问？\n- 是 -> Q1\n- 否 -> A1\nA1: 结论 | 做", "循环"),
    ("# x\nQ1: 问？\n- 是 -> A1\n- 否 -> A1\nA1: 结论 | 做\nA2: 没人指向 | 做", "没有任何选项指向"),
    ("# x\nQ1: 问？\n- 是 -> Q1x\n- 否 -> A1\nA1: 结论 | 做", "不存在"),
    ("没有标题\nQ1: x", "以“# 标题”开头"),
    ("# x\n这行看不懂\n", "看不懂"),
])
def test_flow_validation(bad, needle):
    with pytest.raises(flows_mod.FlowError) as e:
        flows_mod.parse(bad)
    assert needle in "；".join(e.value.errors)


def test_flow_api_and_admin_editing(client):
    assert client.get("/api/flows").json()
    f = client.get("/api/flows/电机过热").json()
    assert f["nodes"][f["start"]]["type"] == "q" and f["safety"]
    assert client.get("/api/flows/nope").status_code == 404
    # admin: dry run, save, find, edit, delete
    chk = client.post("/api/admin/flows/check", headers=H, json={"source": GOOD}).json()
    assert chk["ok"] and chk["flows"][0]["questions"] == 2
    assert client.post("/api/admin/flows/check", headers=H, json={"source": "# x"}).json()["ok"] is False
    assert client.put("/api/admin/flows", headers=H, json={"source": "# x"}).status_code == 400
    assert client.put("/api/admin/flows", json={"source": GOOD}).status_code == 401
    saved = client.put("/api/admin/flows", headers=H, json={"source": GOOD}).json()
    assert saved["id"] == "测试流程"
    assert client.get("/api/flows?q=设备坏了").json()[0]["id"] == "测试流程"
    renamed = client.put("/api/admin/flows", headers=H, json={"source": GOOD.replace("测试流程", "改名流程"), "replace_id": "测试流程"}).json()
    assert renamed["id"] == "改名流程" and client.get("/api/flows/测试流程").status_code == 404
    assert client.delete("/api/admin/flows/改名流程", headers=H).json()["result"] == "deleted"
    # a built-in cannot be deleted until the plant has edited it; deleting the edit brings it back
    assert client.delete("/api/admin/flows/电机过热", headers=H).status_code == 400
    src = next(x for x in client.get("/api/admin/flows", headers=H).json() if x["id"] == "电机过热")["source"]
    client.put("/api/admin/flows", headers=H, json={"source": src.replace("A1: 机械负载过大", "A1: 机械负载太大了")})
    assert client.get("/api/flows/电机过热").json()["nodes"]["A1"]["title"] == "机械负载太大了"
    assert client.delete("/api/admin/flows/电机过热", headers=H).json()["result"] == "restored"
    assert client.get("/api/flows/电机过热").json()["nodes"]["A1"]["title"] == "机械负载过大"


def test_flow_feedback_stats_and_diagnose_suggestion(client):
    assert client.post("/api/flows/电机过热/feedback", json={"node": "A1", "helped": True}).status_code == 200
    client.post("/api/flows/电机过热/feedback", json={"node": "A2", "helped": False})
    assert client.post("/api/flows/nope/feedback", json={}).status_code == 404
    st = client.get("/api/admin/stats", headers=H).json()
    assert st["flows"][0] == {"id": "电机过热", "n": 2, "helped": 1, "title": "电机过热"}
    r = client.post("/api/diagnose", data={"note": "电机特别烫，摸不了"}).json()
    assert r["flows"] and r["flows"][0]["id"] == "电机过热"


def test_flows_permission_follows_knowledge(client):
    tok = client.post("/api/admin/accounts", headers=H, json={"name": "甲", "perms": ["equipment"]}).json()["token"]
    h2 = {"Authorization": f"Bearer {tok}"}
    assert client.put("/api/admin/flows", headers=h2, json={"source": GOOD}).status_code == 403
    tok2 = client.post("/api/admin/accounts", headers=H, json={"name": "乙", "perms": ["knowledge"]}).json()["token"]
    assert client.put("/api/admin/flows", headers={"Authorization": f"Bearer {tok2}"}, json={"source": GOOD}).status_code == 200


# ---------------------------------------------------------------- device types
def test_series_categories(client):
    from app.kb import guess_category
    assert guess_category("S7-200 SMART CPU") == "PLC" and guess_category("ControlLogix 1756") == "PLC"
    assert guess_category("ATV320") == "变频器" and guess_category("软启动器 PSTX") == "软启动器"
    cats = {s["id"]: s["category"] for s in client.get("/api/series").json()}
    assert cats["ATV320"] == "变频器"
    assert client.post("/api/admin/series/category", headers=H, json={"series": "ATV320", "category": "PLC"}).status_code == 200
    assert {s["id"]: s["category"] for s in client.get("/api/series").json()}["ATV320"] == "PLC"
    assert client.post("/api/admin/series/category", headers=H, json={"series": "ATV320", "category": "乱写"}).status_code == 400
    assert client.post("/api/admin/series/category", headers=H, json={"series": "NOPE999", "category": "PLC"}).status_code == 404
    assert any(s["id"] == "ATV320" and s["category"] == "PLC" for s in client.get("/api/admin/series", headers=H).json())


# ---------------------------------------------------------------- attention ranking
def _dev(i, **kw):
    return {"id": f"d{i}", "tag": f"P-{i}", "name": "", "location": "", "created": 0, **kw}


def test_risk_scoring_reasons():
    now = 1_000_000_000
    devs = [_dev(1), _dev(2), _dev(3), _dev(4, interval_days=30, last_maint=now - 60 * DAY)]
    log = [{"eq": "d1", "ts": now - d * DAY, "code": "OCF"} for d in (1, 5, 9)]            # three of the same code this month
    log += [{"eq": "d2", "ts": now - 80 * DAY, "code": "OHF"}]                              # one old fault
    log += [{"eq": "d3", "ts": now - d * DAY, "code": c} for d, c in ((150, "A"), (110, "B"), (70, "C"), (65, "D"))]  # gaps 40, 40, 5 days
    out = risk.rank(devs, log, [], now)
    by = {r["tag"]: r for r in out}
    assert out[0]["tag"] == "P-1" and by["P-1"]["level"] == "高"
    assert any("OCF 3 次" in r for r in by["P-1"]["reasons"])
    assert by["P-2"]["level"] == "低"
    assert any("间隔在缩短" in r for r in by["P-3"]["reasons"])
    assert any("超期 30 天" in r for r in by["P-4"]["reasons"]) and by["P-4"]["level"] == "中"  # a month overdue is worth a look
    assert risk.rank([_dev(9)], [], [], now) == []  # nothing recorded -> nothing to flag
    q = [{"k": "query", "ts": now - DAY, "eq": "P-9"}] * 6
    assert risk.rank([_dev(9)], [], q, now)[0]["reasons"] == ["最近 30 天被查询 6 次"]


def test_attention_endpoint_and_digest(client, monkeypatch):
    d = client.post("/api/admin/equipment", headers=H, json={"tag": "H-1", "name": "泵"}).json()
    for _ in range(3):
        client.post(f"/api/admin/equipment/{d['id']}/history", headers=H, json={"code": "OCF"})
    a = client.get("/api/admin/attention", headers=H).json()
    assert a[0]["tag"] == "H-1" and a[0]["level"] in ("中", "高")
    assert client.get("/api/admin/attention").status_code == 401
    # a high-risk device alone is enough for the daily digest
    for _ in range(3):
        client.post(f"/api/admin/equipment/{d['id']}/history", headers=H, json={"code": "OHF"})
    msg = main.maint_digest()
    assert msg and "重点关注" in msg[1] and "H-1" in msg[1]


# ---------------------------------------------------------------- built-in flow library
def test_builtin_library_quality():
    base = Path("data") / "flows"
    ids, total = set(), 0
    for name in flows_mod.BUILTIN_FILES:
        for f in flows_mod.parse((base / name).read_text(encoding="utf-8")):
            total += 1
            assert f["id"] not in ids, f"duplicate flow {f['title']}"
            ids.add(f["id"])
            assert f["keywords"] and f["cats"], f"{f['title']}: needs 症状 and 类别"
            assert f["safety"], f"{f['title']}: needs a 安全 line"
            for nid, n in f["nodes"].items():
                if n["type"] == "a":
                    assert len(n["detail"]) >= 12, f"{f['title']} {nid}: conclusion without advice"
    assert total >= 55
    assert len(main.flows.list()) == total


@pytest.mark.parametrize("q,title", [
    ("变频器报过压", "变频器过电压"), ("空开跳闸", "断路器频繁跳闸"), ("接触器嗡嗡响", "接触器吸合异常"),
    ("皮带秤不准", "皮带秤计量不准"), ("PLC输出没反应", "PLC 输出点不动作"), ("触摸屏黑屏", "触摸屏（HMI）黑屏"),
    ("温度显示不对", "热电偶或热电阻"), ("水泵打不上水", "水泵不出水"), ("液位不准", "液位计显示不准"),
    ("编码器丢脉冲", "编码器计数不准"), ("Modbus通讯失败", "Modbus RTU"), ("皮带跑偏保护", "皮带机保护"),
    ("漏保跳闸", "漏电保护器跳闸"), ("伺服位置偏差过大", "伺服驱动器报警"),
])
def test_symptom_search_finds_the_right_flow(q, title):
    hits = main.flows.search(q)
    assert hits and title in hits[0]["title"], (q, [h["title"] for h in hits])


# ---------------------------------------------------------------- menu groups
def test_menu_groups(client):
    gs = client.get("/api/flows/groups").json()
    names = [g["name"] for g in gs]
    assert names[:5] == ["变频器与伺服", "低压电器与供电", "电机与现场设备", "PLC、触摸屏与通讯", "仪表与传感器"]
    assert sum(g["count"] for g in gs) == len(main.flows.list())
    inside = client.get("/api/flows", params={"group": "仪表与传感器"}).json()
    assert inside and all(f["group"] == "仪表与传感器" for f in inside) and len(inside) == gs[4]["count"]
    # a plant-defined group shows up after the built-in ones; without 分组 the first 类别 decides
    own = GOOD.replace("症状:", "类别: 变频器\n分组: 本厂专用\n症状:")
    client.put("/api/admin/flows", headers=H, json={"source": own})
    assert client.get("/api/flows/groups").json()[-1] == {"name": "本厂专用", "count": 1}
    plain = GOOD.replace("# 测试流程", "# 另一个").replace("症状:", "类别: PLC\n症状:")
    assert client.put("/api/admin/flows", headers=H, json={"source": plain}).json()["group"] == "PLC、触摸屏与通讯"
    assert client.get("/api/flows/groups").status_code == 200  # not swallowed by /api/flows/{id}
