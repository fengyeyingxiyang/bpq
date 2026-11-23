"""Symptom-based troubleshooting flows (decision trees) for people who have no fault code to type.

A flow is written as plain text so a maintenance engineer can edit it without any tool:

    # 电机过热                      <- title (starts a new flow)
    类别: 变频器 电机               <- optional, free words
    症状: 电机烫 发烫 过热 温度高    <- words people use for this problem (used to find the flow)
    安全: 先断电、上锁挂牌再检查。    <- optional, shown above the first question
    Q1: 电机电流是否超过铭牌额定值？ <- a question; node names start with Q (question) or A (conclusion)
    - 超过 -> Q2                     <- an answer and where it leads
    - 没超过 -> A1
    A1: 机械负载过大 | 先处理卡阻……   <- a conclusion: title | what to do

Built-in flows live in data/flows/flows.txt; the plant's own live in local/flows.json and replace a built-in one of the same id.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

from .config import data_file

MAX_FLOWS = 300
GROUP_ORDER = ["变频器与伺服", "低压电器与供电", "电机与现场设备", "PLC、触摸屏与通讯", "仪表与传感器"]
_CAT_GROUP = {"变频器": GROUP_ORDER[0], "伺服": GROUP_ORDER[0], "低压电器": GROUP_ORDER[1], "软启动器": GROUP_ORDER[1],
              "电机": GROUP_ORDER[2], "PLC": GROUP_ORDER[3], "HMI/触摸屏": GROUP_ORDER[3], "传感器/仪表": GROUP_ORDER[4]}
BUILTIN_FILES = ("flows.txt", "flows_drives.txt", "flows_electrical.txt", "flows_plc.txt", "flows_instruments.txt", "flows_equipment.txt")
MAX_SOURCE = 20000
_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,19}$")
_OPT = re.compile(r"^[-－–•]\s*(.+?)\s*(?:->|→|＝>|=>)\s*([A-Za-z][A-Za-z0-9_]*)\s*$")


class FlowError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("；".join(errors))
        self.errors = errors


def slug(title: str) -> str:
    s = re.sub(r"[^0-9A-Za-z一-鿿]+", "-", title.strip().lower()).strip("-")
    return s[:40] or "flow"


def _split(text: str) -> list[tuple[str, int]]:
    """Cut a text into one chunk per '# title' line."""
    chunks: list[list] = []
    for n, raw in enumerate(text.replace("\r", "").split("\n"), 1):
        if re.match(r"^#\s*\S", raw.strip()) and not raw.strip().startswith("##"):
            chunks.append([raw.strip() + "\n", n])
        elif chunks:
            chunks[-1][0] += raw + "\n"
        elif raw.strip():
            raise FlowError([f"第 {n} 行：流程要以“# 标题”开头"])
    return [(c[0].rstrip() + "\n", c[1]) for c in chunks]


def parse_one(chunk: str, first_line: int = 1) -> dict:
    errs: list[str] = []
    flow = {"title": "", "cats": [], "group": "", "keywords": [], "safety": "", "start": "", "nodes": {}}
    cur: dict | None = None
    for off, raw in enumerate(chunk.split("\n")):
        n = first_line + off
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("#"):
            flow["title"] = line.lstrip("#").strip()[:60]
            continue
        m = _OPT.match(line)
        if m:
            if not cur or cur["type"] != "q":
                errs.append(f"第 {n} 行：选项必须写在某个问题 Q… 的下面")
            else:
                cur["options"].append({"label": m.group(1)[:60], "to": m.group(2)})
            continue
        if not re.search(r"[:：]", line):
            errs.append(f"第 {n} 行看不懂：{line[:30]}")
            continue
        key, val = re.split(r"\s*[:：]\s*", line, maxsplit=1)
        if key in ("类别", "分类"):
            flow["cats"] = val.split()[:8]
        elif key in ("分组", "菜单"):
            flow["group"] = val.strip()[:20]
        elif key in ("症状", "关键词"):
            flow["keywords"] = list(dict.fromkeys(w for w in re.split(r"[\s,，、;；]+", val) if w))[:40]  # no repeats: a word typed twice must not count twice
        elif key == "安全":
            flow["safety"] = val[:300]
        elif key in ("起点", "开始"):
            flow["start"] = val.strip()
        elif key and key[0] in "QqAa" and _ID.match(key):
            nid = key[0].upper() + key[1:]
            if nid in flow["nodes"]:
                errs.append(f"第 {n} 行：节点 {nid} 重复")
            if nid[0] == "Q":
                cur = {"type": "q", "text": val[:300], "options": []}
            else:
                title, _, detail = val.partition("|")
                cur = {"type": "a", "title": title.strip()[:80], "detail": detail.strip()[:1500]}
                if not cur["title"]:
                    errs.append(f"第 {n} 行：结论 {nid} 需要标题（格式：A1: 标题 | 处理办法）")
            flow["nodes"][nid] = cur
        else:
            errs.append(f"第 {n} 行：不认识“{key}”（可用：类别、症状、安全、起点，或 Q1 / A1 节点）")
    errs += _check(flow)
    if errs:
        raise FlowError(errs)
    if not flow["group"]:
        flow["group"] = next((_CAT_GROUP[c] for c in flow["cats"] if c in _CAT_GROUP), "其他")
    flow["id"] = slug(flow["title"])
    flow["source"] = chunk.strip() + "\n"
    return flow


def _check(flow: dict) -> list[str]:
    errs: list[str] = []
    nodes = flow["nodes"]
    if not flow["title"]:
        errs.append("缺少标题（# 标题）")
    if not nodes:
        return errs + ["没有任何问题或结论"]
    if not flow["start"]:
        flow["start"] = next(iter(nodes))
    if flow["start"] not in nodes:
        errs.append(f"起点 {flow['start']} 不存在")
        return errs
    for nid, nd in nodes.items():
        if nd["type"] == "q":
            if not nd["text"]:
                errs.append(f"问题 {nid} 没有内容")
            if len(nd["options"]) < 2:
                errs.append(f"问题 {nid} 至少要有 2 个选项")
            for o in nd["options"]:
                if o["to"] not in nodes:
                    errs.append(f"问题 {nid} 的选项“{o['label']}”指向不存在的 {o['to']}")
    if errs:
        return errs
    seen: set[str] = set()
    state: dict[str, int] = {}

    def walk(nid: str, path: list[str]) -> None:
        if state.get(nid) == 1:
            errs.append("流程里有循环：" + " → ".join(path[path.index(nid):] + [nid]))
            return
        if state.get(nid) == 2:
            return
        state[nid] = 1
        seen.add(nid)
        for o in nodes[nid].get("options", []):
            walk(o["to"], path + [nid])
        state[nid] = 2

    walk(flow["start"], [])
    lost = [k for k in nodes if k not in seen]
    if lost:
        errs.append("这些节点没有任何选项指向它们：" + "、".join(lost[:5]))
    if not any(nodes[k]["type"] == "a" for k in seen):
        errs.append("流程里没有结论 A…")
    return errs


def parse(text: str) -> list[dict]:
    if len(text) > MAX_SOURCE * 20:
        raise FlowError(["文本太长"])
    out, errs, ids = [], [], set()
    for chunk, line in _split(text):
        try:
            f = parse_one(chunk, line)
        except FlowError as exc:
            title = chunk.split("\n", 1)[0].lstrip("# ").strip()
            errs += [f"《{title}》{e}" for e in exc.errors]
            continue
        if f["id"] in ids:
            errs.append(f"《{f['title']}》标题重复")
        ids.add(f["id"])
        out.append(f)
    if errs:
        raise FlowError(errs)
    if not out:
        raise FlowError(["没有找到流程（以“# 标题”开头）"])
    return out


def _public(f: dict, full: bool = False) -> dict:
    base = {k: f[k] for k in ("id", "title", "cats", "group", "keywords", "builtin")}
    base["steps"] = sum(1 for n in f["nodes"].values() if n["type"] == "q")
    if full:
        base.update({k: f[k] for k in ("safety", "start", "nodes")})
    return base


def _bigrams(s: str) -> set[str]:
    s = re.sub(r"\s+", "", s.lower())
    return {s[i:i + 2] for i in range(len(s) - 1)}


class Flows:
    def __init__(self, data_dir: str | Path, local_file: str | Path):
        self.data_dir = data_dir
        self.local_file = Path(local_file)
        self._lock = threading.Lock()
        self._all: dict[str, dict] = {}
        self.reload()

    # ------------------------------------------------------------ loading
    def _local(self) -> dict[str, str]:
        try:
            d = json.loads(self.local_file.read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def reload(self) -> None:
        flows: dict[str, dict] = {}
        for name in BUILTIN_FILES:  # one bad or missing file must not hide the others
            try:
                for f in parse(data_file(self.data_dir, f"flows/{name}").read_text(encoding="utf-8")):
                    flows[f["id"]] = {**f, "builtin": True, "edited": False}
            except (OSError, FlowError):
                pass
        for fid, src in self._local().items():
            try:
                f = parse(src)[0]
            except FlowError:
                continue
            flows[f["id"]] = {**f, "builtin": False, "edited": fid in flows}
        with self._lock:
            self._all = flows

    def _save_local(self, d: dict[str, str]) -> None:
        self.local_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.local_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.local_file)

    # ------------------------------------------------------------ reading
    def list(self, full: bool = False) -> list[dict]:
        with self._lock:
            rows = list(self._all.values())
        out = []
        for f in sorted(rows, key=lambda x: (x["builtin"], x["title"])):
            row = _public(f)
            if full:
                row.update({"source": f["source"], "edited": f.get("edited", False)})
            out.append(row)
        return out

    def get(self, fid: str) -> dict:
        with self._lock:
            return _public(self._all[fid], full=True)

    def source(self, fid: str) -> str:
        with self._lock:
            return self._all[fid]["source"]

    def groups(self) -> list[dict]:
        """The menu: group names in a fixed order (the plant's own groups after), with how many flows each holds."""
        with self._lock:
            rows = list(self._all.values())
        n: dict[str, int] = {}
        for f in rows:
            n[f["group"]] = n.get(f["group"], 0) + 1
        order = [g for g in GROUP_ORDER if g in n] + sorted(g for g in n if g not in GROUP_ORDER)
        return [{"name": g, "count": n[g]} for g in order]

    def search(self, query: str, category: str = "", limit: int = 5, group: str = "") -> list[dict]:
        q = re.sub(r"\s+", "", (query or "").lower())
        with self._lock:
            rows = list(self._all.values())
        df: dict[str, int] = {}  # a word that tags many flows ("PLC") says little about which one is meant
        for f in rows:
            for w in set(k.lower() for k in f["keywords"]):
                df[w] = df.get(w, 0) + 1
        scored = []
        for f in rows:
            if category and f["cats"] and category not in f["cats"]:
                continue
            if group and f["group"] != group:
                continue
            score = 0
            if q:
                for w in f["keywords"]:
                    w = w.lower()
                    weight = 4 if df.get(w, 1) <= 2 else max(1.0, 8 / df[w])
                    if w in q:
                        score += weight
                    elif len(w) >= 3 and re.search(".{0,2}".join(re.escape(c) for c in w), q):
                        score += weight * 0.75  # "电机特别烫" still finds the keyword "电机烫"
                if f["title"].lower() in q:
                    score += 4
                score += min(3, len(_bigrams(q) & _bigrams(f["title"] + " ".join(f["keywords"]))) // 2)
            if score or not q:
                scored.append((score, f))
        scored.sort(key=lambda t: (-t[0], t[1]["title"]))
        if q and scored:  # weak, accidental overlaps (a shared two-character word) are noise next to a clear hit
            floor = max(3, 0.4 * scored[0][0])
            scored = [t for t in scored if t[0] >= floor]
        return [_public(f) for _, f in scored[:limit]]

    # ------------------------------------------------------------ editing
    def save(self, source: str, replace_id: str = "") -> dict:
        if len(source) > MAX_SOURCE:
            raise FlowError(["一个流程的文字太长了"])
        flows = parse(source)
        if len(flows) != 1:
            raise FlowError(["一次只能保存一个流程（只能有一个“# 标题”）"])
        f = flows[0]
        with self._lock:
            local = self._local()
            if f["id"] not in self._all and len(self._all) >= MAX_FLOWS:
                raise FlowError(["流程数量已达上限"])
            if replace_id and replace_id != f["id"]:
                local.pop(replace_id, None)
            local[f["id"]] = f["source"]
            self._save_local(local)
        self.reload()
        return self.get(f["id"])

    def delete(self, fid: str) -> str:
        """'deleted' for the plant's own flow, 'restored' when a built-in one is back, KeyError if unknown."""
        with self._lock:
            local = self._local()
            builtin = self._all.get(fid, {}).get("builtin", False)
            if fid in local:
                local.pop(fid)
                self._save_local(local)
            elif not builtin:
                raise KeyError(fid)
            else:
                raise ValueError("内置流程没有被修改过，不能删除")
        self.reload()
        return "restored" if fid in self._all else "deleted"
