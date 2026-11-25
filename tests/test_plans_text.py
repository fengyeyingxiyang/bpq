import json
from pathlib import Path

import pytest

from app import main, plans_text
from tests.test_extract_api import H, client  # noqa: F401

SIMPLE = """# 皮带机软启动改造
类别: 输送设备
关键词: 皮带、输送机，软启动
概述: 用变频器代替直接启动，减小冲击。
确认:
- 皮带多长？电机功率多大？
## 方案思路
- 第一条思路，写得比较长，
  折到了下一行。
- 第二条思路。
## 调试步骤
- 先空载点动。
安全:
- 改接线前先断电。
"""


@pytest.fixture(autouse=True)
def _clean():
    p = Path(main.settings.local_dir) / "plans.json"
    p.unlink(missing_ok=True)
    main.plans.reload()
    yield
    p.unlink(missing_ok=True)
    main.plans.reload()


def test_builtin_plans_survive_a_text_round_trip():
    doc = json.loads((Path(__file__).resolve().parent.parent / "data" / "plans" / "plans.json").read_text(encoding="utf-8"))
    doc.pop("_note", None)
    back, errs, warns = plans_text.parse(plans_text.render(doc))
    assert errs == [] and warns == []
    assert back == doc  # nothing is lost going to text and back, generic fallback included


def test_parse_simple_plan_and_auto_fields():
    doc, errs, warns = plans_text.parse(SIMPLE)
    assert errs == []
    p = doc["plans"][0]
    assert p["title"] == "皮带机软启动改造" and p["keywords"] == ["皮带", "输送机", "软启动"]  # mixed separators all work
    assert p["id"].startswith("plan_") and p["manual_terms"] == []
    assert p["sections"][0]["items"] == ["第一条思路，写得比较长， 折到了下一行。", "第二条思路。"]  # wrapped line joins its item
    assert p["confirm"] == ["皮带多长？电机功率多大？"] and p["safety"] == ["改接线前先断电。"]
    # without a keyword line the words come from the title, with a hint to the author
    doc2, errs2, warns2 = plans_text.parse(SIMPLE.replace("关键词: 皮带、输送机，软启动\n", ""))
    assert errs2 == [] and "皮带机软启动改造" in doc2["plans"][0]["keywords"] and warns2 and "自动生成" in warns2[0]
    # the id stays the same for the same title, so re-saving does not create a new plan
    assert plans_text.parse(SIMPLE)[0]["plans"][0]["id"] == p["id"]


def test_plain_lines_without_dashes_and_fullwidth_marks():
    text = "＃ 测试方案\n类别：泵\n关键词：泵\n概述：一句话\n## 步骤\n先做这个\n再做那个\n"
    doc, errs, _ = plans_text.parse(text)
    assert errs == [] and doc["plans"][0]["sections"][0]["items"] == ["先做这个", "再做那个"]


def test_errors_say_what_and_where():
    for text, expect in (
        ("随便写点什么\n", "第 1 行"),
        ("# 只有名字\n", "概述"),
        ("# A\n概述: x\n", "还没有小节"),
        ("# A\n概述: x\n## 空小节\n", "是空的"),
        ("# A\n关键词: a\n概述: x\n## s\n- 1\n# A\n关键词: b\n概述: y\n## s\n- 2\n", "重复"),
        ("", "没有找到方案"),
    ):
        doc, errs, _ = plans_text.parse(text)
        assert doc is None and any(expect in e for e in errs), (text, errs)


def test_generic_plan_and_api_roundtrip(client):
    body = client.get("/api/admin/plans/text", headers=H).json()
    assert body["custom"] is False and "# " in body["text"] and body["skeleton"].startswith("# 方案名称")
    chk = client.post("/api/admin/plans/check", headers=H, json={"text": body["text"]}).json()
    assert chk["ok"] and len(chk["plans"]) == 11
    bad = client.post("/api/admin/plans/check", headers=H, json={"text": "# x\n"}).json()
    assert bad["ok"] is False and bad["errors"]
    # add a plan in plain text and use it from the plan page
    text = body["text"] + "\n" + SIMPLE
    r = client.put("/api/admin/plans/text", headers=H, json={"text": text})
    assert r.status_code == 200 and r.json()["plans"] == 11 and r.json()["warnings"] == []
    assert client.get("/api/admin/plans/text", headers=H).json()["custom"] is True
    assert "皮带机软启动改造" in client.get("/api/admin/plans/text", headers=H).json()["text"]
    assert "皮带机软启动改造" in [p["title"] for p, _ in main.plans.match("想给皮带机做软启动改造", limit=5)]  # the new plan is found by its keywords
    assert client.put("/api/admin/plans/text", headers=H, json={"text": "# x\n"}).status_code == 400
    assert main.plans.plans  # a rejected save changes nothing
    assert client.delete("/api/admin/plans", headers=H).status_code == 200
    assert len(main.plans.plans) == 10
    # permissions: the text endpoints sit under the same "knowledge" permission as the JSON ones
    from app.accounts import required

    assert required("PUT", "plans/text") == required("PUT", "plans") and required("POST", "plans/check") == required("PUT", "plans")
    assert client.put("/api/admin/plans/text", json={"text": SIMPLE}).status_code == 401
