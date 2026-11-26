"""The troubleshooting knowledge (fault families) written as plain text instead of JSON.

    # 过电流（输出电流超限）                  <- one "# title" line starts a fault family
    编号: overcurrent                          <- optional (made from the title)
    故障码: OCF、OC1、F0001                     <- general codes
    关键词: 过电流、过流、overcurrent           <- words in manual entries / user text that point here
    品牌故障码:                                <- same code means different things per brand
    - ABB: 2310
    - 西门子: F30001、F07801
    原理: 一两句话说明这类故障是怎么回事。
    常见原因:                                  <- "原因 => 怎么判断"
    - 加速时间太短 => 加速过程中跳，延长加速时间后消失
    排查顺序:
    - 先断电放电，记下故障时的状态
    不要这样做:
    - 不要反复复位强行再启动
    停机联系厂家: 脱开电机后空载仍然立即跳……
    追问:                                      <- optional
    - 什么时候跳？
    现场经验:                                  <- optional
    - 皮带机满载启动最常见……

    # 症状对应                                 <- optional, at most once: user wording -> families
    - 启动就跳、上电就跳 => 短路/接地、过电流    <- families by title or 编号, most likely first

parse() returns the same dict the JSON file held, so the rest of the program is unchanged.
"""
from __future__ import annotations

import hashlib
import re

from .expert import validate

SCALARS = {"id": ("编号", "id"), "mechanism": ("原理", "说明", "mechanism"), "stop": ("停机联系厂家", "停机", "联系厂家", "stop")}
WORDS = {"codes": ("故障码", "故障代码", "代码", "codes"), "keywords": ("关键词", "匹配词", "keywords")}
LISTS = {"causes": ("常见原因", "原因", "causes"), "steps": ("排查顺序", "排查步骤", "步骤", "steps"), "avoid": ("不要这样做", "禁忌", "avoid"),
         "ask": ("追问", "需要追问", "ask"), "field": ("现场经验", "经验", "field"), "brand_codes": ("品牌故障码", "品牌代码", "brand_codes")}
_KEY_OF = {n.lower(): k for group in (SCALARS, WORDS, LISTS) for k, names in group.items() for n in names}
_LINE = re.compile(r"^\s*([^\s:：]{1,16})\s*[:：]\s*(.*)$")
_BULLET = re.compile(r"^\s*(?:[-*•·]|[－＊])\s+(.*)$")
_SPLIT = re.compile(r"[,，、;；\s]+")
_ARROW = re.compile(r"\s*(?:=>|＝＞|⇒)\s*")
SYMPTOM_TITLES = ("症状对应", "症状")

SKELETON = """# 故障类别名称（如：电机轴承过热）
编号: bearing_heat
故障码: OH、E-OH
关键词: 过热、发烫、温度高
原理: 一两句话说明这类故障是怎么回事。
常见原因:
- 第一个常见原因 => 现场怎么判断是它
- 第二个常见原因 => 现场怎么判断是它
排查顺序:
- 第一步先做什么
- 第二步做什么
不要这样做:
- 不要做的事
停机联系厂家: 出现什么情况就停止处理，联系厂家
追问:
- 要向用户问清楚的问题？
现场经验:
- 本厂的实际经验
"""


def _words(s: str, phrases: bool = False) -> list[str]:
    """Split on , ， 、 ; ；  With phrases=True a space stays inside a word ("over current") when a separator is used;
    a list written with spaces only is split on the spaces."""
    s = s.strip()
    if phrases and re.search(r"[,，、;；]", s):
        parts = re.split(r"[,，、;；]+", s)
    else:
        parts = _SPLIT.split(s)
    out: list[str] = []
    for w in parts:
        w = " ".join(w.split())
        if w and w not in out:
            out.append(w)
    return out


def _slug(title: str) -> str:
    return "fam_" + hashlib.sha1(title.strip().encode("utf-8")).hexdigest()[:8]


def parse(text: str) -> tuple[dict | None, list[str], list[str]]:
    """(doc, errors, warnings). doc is None when there are errors."""
    errors: list[str] = []
    warnings: list[str] = []
    fams: list[dict] = []
    symptom_lines: list[tuple[int, str]] = []
    cur: dict | None = None
    in_symptoms = False
    sec: str | None = None  # the list being filled
    scalar: str | None = None  # the scalar a following plain line continues
    bullets = False

    def put_item(no: int, line: str, bullet: bool) -> None:
        nonlocal bullets
        assert cur is not None and sec is not None
        if bullet:
            bullets = True
        elif sec != "brand_codes" and cur[sec] and bullets:  # wrapped rest of the item above
            prev = cur[sec][-1]
            if sec == "causes":
                prev["tell" if prev["tell"] else "c"] += " " + line
            else:
                cur[sec][-1] = (prev + " " + line).strip()
            return
        if sec == "causes":
            parts = _ARROW.split(line, 1)
            if len(parts) == 2:
                cur[sec].append({"c": parts[0].strip(), "tell": parts[1].strip()})
            else:
                cur[sec].append({"c": line.strip(), "tell": ""})
                errors.append(f"第 {no} 行：原因要写成「原因 => 怎么判断」（缺少 =>）")
        elif sec == "brand_codes":
            m = _LINE.match(line)
            if not m:
                errors.append(f"第 {no} 行：品牌故障码要写成「- 品牌: 代码1、代码2」")
            else:
                cur["brand_codes"].setdefault(m.group(1), [])
                for c in _words(m.group(2)):
                    if c not in cur["brand_codes"][m.group(1)]:
                        cur["brand_codes"][m.group(1)].append(c)
        else:
            cur[sec].append(line)

    for no, raw in enumerate(text.replace("﻿", "").replace("\r", "").split("\n"), 1):
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        head = re.match(r"^(#{1,2}|＃{1,2})\s*(.*)$", line)
        if head and head.group(1) in ("#", "＃"):
            title = head.group(2).strip()
            if not title:
                errors.append(f"第 {no} 行：# 后面要写故障类别名称")
                continue
            sec = scalar = None
            if title in SYMPTOM_TITLES:
                in_symptoms, cur = True, None
                continue
            in_symptoms = False
            cur = {"title": title, "codes": [], "keywords": [], "causes": [], "steps": [], "avoid": [], "ask": [], "field": [], "brand_codes": {}}
            fams.append(cur)
            continue
        if in_symptoms:
            b = _BULLET.match(line)
            symptom_lines.append((no, b.group(1).strip() if b else line))
            continue
        if cur is None:
            errors.append(f"第 {no} 行：请先用一行「# 故障类别名称」开头，再写其他内容")
            break
        m = _LINE.match(line)
        key = _KEY_OF.get(m.group(1).lower()) if m and not _BULLET.match(line) else None
        if key:
            val = m.group(2).strip()
            if key in WORDS:
                cur[key] = _words(val, True)
                sec = scalar = None
            elif key in SCALARS:
                cur[key] = re.sub(r"[^\w\-]+", "_", val).strip("_") if key == "id" else val
                sec, scalar = None, key
            else:
                sec, scalar, bullets = key, None, False
                if val:
                    put_item(no, val, True)
            continue
        b = _BULLET.match(line)
        if sec is not None:
            put_item(no, b.group(1).strip() if b else line, bool(b))
        elif scalar in ("mechanism", "stop") and not b:
            cur[scalar] = (cur[scalar] + " " + line).strip()
        else:
            errors.append(f"第 {no} 行：不认识这一行（“{line[:20]}”）。写成「原理: …」这样的设置行，或在「常见原因:」等标题下面用「- 内容」")
    if errors:
        return None, errors[:8], warnings
    if not fams:
        return None, ["没有找到故障类别：每个类别要以一行「# 类别名称」开头"], warnings

    for f in fams:
        f.setdefault("id", _slug(f["title"]))
        f.setdefault("mechanism", "")
        f.setdefault("stop", "")
        if not f["keywords"]:
            warnings.append(f"「{f['title']}」没有写“关键词:”，只能靠故障码和症状对应找到它（建议补充）")
    ids = {f["id"]: f for f in fams}
    by_title = {f["title"]: f["id"] for f in fams}
    symptoms: list[dict] = []
    for no, line in symptom_lines:
        parts = _ARROW.split(line, 1)
        if len(parts) != 2 or not _words(parts[0]) or not _words(parts[1]):
            errors.append(f"第 {no} 行：症状对应要写成「症状词、症状词 => 类别、类别」")
            continue
        fids = []
        for name in (w.strip() for w in re.split(r"[,，、;；]+", parts[1]) if w.strip()):
            fid = name if name in ids else by_title.get(name)
            if not fid:
                matches = [t for t in by_title if name in t]
                fid = by_title[matches[0]] if len(matches) == 1 else None
            if not fid:
                errors.append(f"第 {no} 行：症状对应里的「{name}」不是上面任何一个类别的名称或编号")
            elif fid not in fids:
                fids.append(fid)
        symptoms.append({"keywords": _words(parts[0]), "families": fids})
    if errors:
        return None, errors[:8], warnings

    out_f = []
    for f in fams:
        d = {k: f[k] for k in ("id", "title", "codes", "keywords", "mechanism", "causes", "steps", "avoid", "stop", "ask", "field")}
        if f["brand_codes"]:
            d["brand_codes"] = f["brand_codes"]
        out_f.append(d)
    doc = {"families": out_f, "symptoms": symptoms}
    errs = []
    for f in out_f:
        label = f"「{f['title']}」"
        for k, name in (("mechanism", "原理:"), ("stop", "停机联系厂家:"), ("causes", "常见原因:"), ("steps", "排查顺序:"), ("avoid", "不要这样做:")):
            if not f[k]:
                errs.append(f"{label}缺少“{name}”")
        for c in f["causes"]:
            if not c["tell"]:
                errs.append(f"{label}的原因「{c['c'][:12]}」缺少“=> 怎么判断”")
    if not errs:
        errs = validate(doc)
    if errs:
        return None, errs[:8], warnings
    return doc, [], warnings


def _join(words: list[str]) -> str:
    """"、"-joined; a lone word that contains a space gets a closing "、" so it is not split again on reading."""
    return "、".join(words) + ("、" if len(words) == 1 and " " in words[0] else "")


def render(doc: dict) -> str:
    """The knowledge as editable text (the reverse of parse)."""
    out: list[str] = []
    title_of = {f["id"]: f["title"] for f in doc.get("families", [])}
    for f in doc.get("families", []):
        out += [f"# {f['title']}", f"编号: {f['id']}"]
        if f.get("codes"):
            out.append("故障码: " + _join(f["codes"]))
        if f.get("keywords"):
            out.append("关键词: " + _join(f["keywords"]))
        if f.get("brand_codes"):
            out.append("品牌故障码:")
            out += [f"- {b}: " + "、".join(codes) for b, codes in f["brand_codes"].items()]
        out.append(f"原理: {f['mechanism']}")
        out.append("常见原因:")
        out += [f"- {c['c']} => {c['tell']}" for c in f["causes"]]
        out.append("排查顺序:")
        out += [f"- {t}" for t in f["steps"]]
        out.append("不要这样做:")
        out += [f"- {t}" for t in f["avoid"]]
        out.append(f"停机联系厂家: {f['stop']}")
        for key, label in (("ask", "追问:"), ("field", "现场经验:")):
            if f.get(key):
                out.append(label)
                out += [f"- {t}" for t in f[key]]
        out.append("")
    if doc.get("symptoms"):
        out.append("# 症状对应")
        for s in doc["symptoms"]:
            out.append("- " + "、".join(s["keywords"]) + " => " + "、".join(title_of.get(i, i) for i in s["families"]))
        out.append("")
    return "\n".join(out).rstrip() + "\n"
