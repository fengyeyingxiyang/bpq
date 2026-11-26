import json

from tests.test_extract_api import client  # noqa: F401
from pathlib import Path

from app import expert_text
from app.expert import validate

BUILTIN = Path(__file__).resolve().parent.parent / "data" / "expert" / "families.json"


def _doc():
    d = json.loads(BUILTIN.read_text(encoding="utf-8"))
    d.pop("_note", None)
    return d


def test_builtin_knowledge_round_trips_exactly():
    d = _doc()
    text = expert_text.render(d)
    back, errors, warnings = expert_text.parse(text)
    assert errors == [] and back is not None
    assert back == d  # every family, cause, brand code and symptom survives text -> parse
    assert expert_text.render(back) == text  # and rendering again changes nothing
    assert validate(back) == []


def test_minimal_family_gets_id_and_warns_about_keywords():
    t = """# 电机轴承过热
原理: 轴承缺油或磨损导致发热。
常见原因:
- 缺润滑脂 => 轴承处烫手，听到干摩擦声
排查顺序:
- 停机后测轴承温度
不要这样做:
- 不要带病长时间运行
停机联系厂家: 温度持续超过 90 度
"""
    doc, errors, warnings = expert_text.parse(t)
    assert errors == [] and doc["families"][0]["id"].startswith("fam_")
    assert doc["families"][0]["ask"] == [] and doc["families"][0]["field"] == []
    assert any("关键词" in w for w in warnings)


def test_symptoms_accept_title_id_or_part_of_title():
    d = _doc()
    text = expert_text.render(d).split("# 症状对应")[0] + "# 症状对应\n- 一启动就跳 => overcurrent、接地\n"
    doc, errors, _ = expert_text.parse(text)
    assert errors == [], errors
    assert doc["symptoms"][0]["families"][0] == "overcurrent" and len(doc["symptoms"][0]["families"]) == 2


def test_errors_say_which_line():
    def bad(t):
        doc, errors, _ = expert_text.parse(t)
        assert doc is None
        return " ".join(errors)

    assert "第 1 行" in bad("原理: 没有标题\n")
    assert "缺少 =>" in bad("# A\n原理: x\n停机联系厂家: y\n常见原因:\n- 只有原因\n排查顺序:\n- a\n不要这样做:\n- b\n")
    assert "不是上面任何一个类别" in bad(expert_text.render(_doc()) + "- 某症状 => 不存在的类别\n")
    assert "缺少“原理:”" in bad("# A\n停机联系厂家: y\n常见原因:\n- c => t\n排查顺序:\n- a\n不要这样做:\n- b\n")
    assert "没有找到故障类别" in bad("// 只有注释\n")
    assert "品牌故障码要写成" in bad("# A\n品牌故障码:\n- 没有冒号\n")


def test_wrapped_lines_continue_previous_item():
    t = """# A
原理: 第一行
接着写
常见原因:
- 原因一 => 判断一
  续行内容
排查顺序:
- 步骤
不要这样做:
- 禁忌
停机联系厂家: 停
"""
    doc, errors, _ = expert_text.parse(t)
    assert errors == [] and doc["families"][0]["mechanism"] == "第一行 接着写"
    assert doc["families"][0]["causes"][0]["tell"] == "判断一 续行内容"


def test_phrase_keywords_and_case_survive():
    d = _doc()
    d["families"][0]["keywords"] = ["over current"]
    d["families"][0]["codes"] = ["TNF", "tnF"]
    back, errors, _ = expert_text.parse(expert_text.render(d))
    assert errors == [] and back["families"][0]["keywords"] == ["over current"] and back["families"][0]["codes"] == ["TNF", "tnF"]
    fam, _, _ = expert_text.parse(expert_text.render(d).replace("关键词: over current、", "关键词: 过流 过电流", 1))
    assert fam["families"][0]["keywords"] == ["过流", "过电流"]  # spaces alone separate words


def test_api_text_roundtrip_and_save(client):
    from app import main
    from tests.test_extract_api import H

    r = client.get("/api/admin/expert/text", headers=H).json()
    assert r["text"].startswith("# ") and "# 症状对应" in r["text"] and "=> " in r["skeleton"]
    chk = client.post("/api/admin/expert/check", headers=H, json={"text": r["text"]}).json()
    assert chk["ok"] and len(chk["families"]) == 18
    bad = client.post("/api/admin/expert/check", headers=H, json={"text": "# A\n乱写\n"}).json()
    assert not bad["ok"] and "第 2 行" in bad["errors"][0]
    new = r["text"].replace("现场经验:\n", "现场经验:\n- 本厂经验：测试条目 XYZ\n", 1)
    s = client.put("/api/admin/expert/text", headers=H, json={"text": new}).json()
    assert s["ok"] and s["families"] == 18
    assert any("XYZ" in x for f in main.expert.families.values() for x in f.get("field", []))
    assert client.put("/api/admin/expert/text", headers=H, json={"text": "# A\n"}).status_code == 400
    assert client.get("/api/admin/expert/text").status_code == 401
    client.delete("/api/admin/expert", headers=H)  # back to the built-in knowledge
    assert not any("XYZ" in x for f in main.expert.families.values() for x in f.get("field", []))
