"""Retrofit plan templates written as plain text (instead of JSON).

    # 水泵 PID 闭环控制                      <- one "# title" line starts a plan
    类别: 泵与风机
    关键词: pid、恒压、恒流量、供水          <- optional: made from the title when left out
    手册词: PID、睡眠、唤醒                  <- optional: words to look for in the manuals
    概述: 用传感器测量压力，变频器内置 PID 自动调速。
    确认:                                    <- what to ask the user first
    - 控制什么量？目标值是多少？
    ## 方案思路                              <- "## name" starts a section; "- " starts an item
    - 闭环结构：传感器 → PID → 频率。
    安全:
    - 改接线前先断电、验电。

The id is optional too (made from the title). A plan whose id is "generic" is the fallback for requests that
match no template. parse() returns the same dict the JSON file held, so the rest of the program is unchanged.
"""
from __future__ import annotations

import hashlib
import re

from .plans import validate

KEYS = {
    "id": ("编号", "id"),
    "category": ("类别", "分类", "category"),
    "keywords": ("关键词", "匹配词", "keywords"),
    "manual_terms": ("手册词", "手册术语", "manual_terms"),
    "summary": ("概述", "简介", "摘要", "summary"),
}
LISTS = {"confirm": ("确认", "需要确认", "先确认", "向用户确认"), "safety": ("安全", "安全提示", "注意安全")}
_KEY_OF = {name.lower(): k for k, names in {**KEYS, **LISTS}.items() for name in names}
_LINE = re.compile(r"^\s*([^\s:：]{1,16})\s*[:：]\s*(.*)$")
_BULLET = re.compile(r"^\s*(?:[-*•·]|[－＊])\s+(.*)$")
_SPLIT = re.compile(r"[,，、;；\s]+")

SKELETON = """# 方案名称（如：皮带机变频软启动改造）
类别: 输送设备
关键词: 皮带、输送机、软启动
概述: 一两句话说明这个方案解决什么问题、适用于什么场合。
确认:
- 要先向用户问清楚的第一件事？
- 要问清楚的第二件事？
## 方案思路
- 第一条思路。
## 器件选型
- 选什么器件、怎么选。
## 接线与参数
- 怎么接线，参数怎么设。
## 调试步骤
- 第一步……
安全:
- 改接线前先断电、上锁挂牌、验电。
"""


def _words(s: str) -> list[str]:
    out: list[str] = []
    for w in _SPLIT.split(s.strip()):
        if w and w.lower() not in (x.lower() for x in out):
            out.append(w)
    return out


def _auto_keywords(title: str, category: str) -> list[str]:
    """Words from the title (and category) when the author gave none: pieces of at least two characters."""
    cleaned = re.sub(r"[（）()【】\[\]/／·:：\-—+＋&]+", " ", title)
    words = [w for w in re.split(r"[\s,，、;；]+", cleaned) if len(w) >= 2]
    words += [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]{1,}", title)]
    if category:
        words.append(category)
    seen: list[str] = []
    for w in words:
        if w.lower() not in (x.lower() for x in seen):
            seen.append(w)
    return seen[:12]


def _slug(title: str) -> str:
    return "plan_" + hashlib.sha1(title.strip().encode("utf-8")).hexdigest()[:8]


def parse(text: str) -> tuple[dict | None, list[str], list[str]]:
    """(doc, errors, warnings). doc is None when there are errors."""
    errors: list[str] = []
    warnings: list[str] = []
    plans: list[dict] = []
    cur: dict | None = None
    sec: dict | None = None  # the list being filled: a section, or the confirm / safety list

    def start_list(target: list, label: str) -> dict:
        return {"label": label, "items": target, "bullets": False}

    def add_item(s: dict, text_: str, bullet: bool) -> None:
        """"- text" always starts an item. A plain line starts one too, unless the list is written with "- "
        markers, in which case it is the wrapped rest of the item above."""
        items = s["items"]
        if bullet or not items or not s["bullets"]:
            items.append(text_)
        else:
            items[-1] = (items[-1] + " " + text_).strip()

    for no, raw in enumerate(text.replace("﻿", "").replace("\r", "").split("\n"), 1):
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        head = re.match(r"^(#{1,2}|＃{1,2})\s*(.*)$", line)
        if head and head.group(1) in ("#", "＃"):
            title = head.group(2).strip()
            if not title:
                errors.append(f"第 {no} 行：# 后面要写方案名称")
                continue
            cur = {"title": title, "sections": [], "confirm": [], "safety": []}
            plans.append(cur)
            sec = None
            continue
        if cur is None:
            errors.append(f"第 {no} 行：请先用一行「# 方案名称」开头，再写其他内容")
            break
        if head:  # "##" section
            title = head.group(2).strip()
            if not title:
                errors.append(f"第 {no} 行：## 后面要写小节名称")
                continue
            items: list[str] = []
            cur["sections"].append({"title": title, "items": items})
            sec = start_list(items, title)
            continue
        m = _LINE.match(line)
        key = _KEY_OF.get(m.group(1).lower()) if m and not _BULLET.match(line) else None
        if key in LISTS:
            sec = start_list(cur[key], m.group(1))
            if m.group(2).strip():
                add_item(sec, m.group(2).strip(), True)
            continue
        if key:
            val = m.group(2).strip()
            if key in ("keywords", "manual_terms"):
                cur[key] = _words(val)
            elif key == "id":
                cur["id"] = re.sub(r"[^\w\-]+", "_", val).strip("_")
            else:
                cur[key] = val
            continue
        b = _BULLET.match(line)
        if sec is None:
            if "summary" in cur and not cur["sections"]:  # a plain line right after the overview continues it
                cur["summary"] = (cur["summary"] + line).strip()
            else:
                errors.append(f"第 {no} 行：不认识这一行（“{line[:20]}”）。先写“概述:”等设置项，或用「## 小节名」开始一个小节")
            continue
        if b:
            sec["bullets"] = True
            add_item(sec, b.group(1).strip(), True)
        else:
            add_item(sec, line, False)
    if errors:
        return None, errors[:8], warnings
    if not plans:
        return None, ["没有找到方案：每个方案要以一行「# 方案名称」开头"], warnings

    doc: dict = {"plans": []}
    for p in plans:
        title = p["title"]
        is_generic = p.get("id") == "generic"
        p.setdefault("id", _slug(title))
        p.setdefault("category", "")
        if not p.get("keywords") and not is_generic:
            p["keywords"] = _auto_keywords(title, p["category"])
            warnings.append(f"「{title}」没有写“关键词:”，已根据名称自动生成：{'、'.join(p['keywords'])}（建议补充用户常说的叫法）")
        p.setdefault("keywords", [])
        p.setdefault("manual_terms", [])
        p.setdefault("summary", "")
        p = {k: p[k] for k in ("id", "title", "category", "keywords", "manual_terms", "summary", "confirm", "sections", "safety")}
        if is_generic:
            doc["generic"] = p
        else:
            doc["plans"].append(p)
    errs = []
    for p in list(doc["plans"]) + ([doc["generic"]] if "generic" in doc else []):
        label = f"「{p['title']}」"
        if not p["summary"].strip():
            errs.append(f"{label}缺少“概述:”（一两句话说明这个方案是什么）")
        if not p["sections"]:
            errs.append(f"{label}还没有小节：用「## 小节名」再加几条「- 内容」")
        for s in p["sections"]:
            if not s["items"]:
                errs.append(f"{label}的小节「{s['title']}」是空的，至少写一条「- 内容」")
    if not doc["plans"] and "generic" in doc:
        errs.append("除了通用方案，至少还要有一个具体方案")
    if not errs:
        errs = validate(doc)  # same rules as the JSON file (duplicate ids, empty keywords, ...)
    if errs:
        return None, errs[:8], warnings
    return doc, [], warnings


def render(doc: dict) -> str:
    """The plans as editable text (the reverse of parse)."""
    out: list[str] = []
    plans = list(doc.get("plans", []))
    if doc.get("generic"):
        plans.append(doc["generic"])
    for p in plans:
        out.append(f"# {p['title']}")
        out.append(f"编号: {p['id']}")
        if p.get("category"):
            out.append(f"类别: {p['category']}")
        if p.get("keywords"):
            out.append("关键词: " + "、".join(p["keywords"]))
        if p.get("manual_terms"):
            out.append("手册词: " + "、".join(p["manual_terms"]))
        out.append(f"概述: {p['summary']}")
        if p.get("confirm"):
            out.append("确认:")
            out += [f"- {t}" for t in p["confirm"]]
        for s in p["sections"]:
            out.append(f"## {s['title']}")
            out += [f"- {t}" for t in s["items"]]
        if p.get("safety"):
            out.append("安全:")
            out += [f"- {t}" for t in p["safety"]]
        out.append("")
    return "\n".join(out).rstrip() + "\n"
