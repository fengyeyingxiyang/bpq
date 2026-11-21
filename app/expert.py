"""Expert layer: general troubleshooting know-how (fault families) kept outside the LLM.

A small local model knows little about drives, so the program classifies each query into
fault families (by code, by the wording of the manual entry, by the symptom the user
describes) and hands the model a ranked checklist to follow, instead of hoping it knows one.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from .config import data_file
from .kb import norm

log = logging.getLogger("expert")


def validate(doc) -> list[str]:
    errs: list[str] = []
    if not isinstance(doc, dict) or not isinstance(doc.get("families"), list) or not doc["families"]:
        return ["最外层必须是 {\"families\": [ ... ]}，且至少有一个故障类别"]
    seen: set[str] = set()
    for i, f in enumerate(doc["families"], 1):
        if not isinstance(f, dict):
            errs.append(f"第 {i} 个类别不是对象")
            continue
        tag = f"类别「{f.get('title') or f.get('id') or i}」"
        for k in ("id", "title", "mechanism", "stop"):
            if not str(f.get(k, "")).strip():
                errs.append(f"{tag}缺少 {k}")
        if f.get("id") in seen:
            errs.append(f"{tag}的 id 重复：{f.get('id')}")
        seen.add(f.get("id"))
        causes = f.get("causes")
        if not isinstance(causes, list) or not causes or not all(isinstance(c, dict) and c.get("c") and "tell" in c for c in causes):
            errs.append(f"{tag}的 causes 每项需要 c 和 tell")
        for k in ("steps", "avoid"):
            if not isinstance(f.get(k), list) or not f[k]:
                errs.append(f"{tag}需要 {k} 列表")
    fam_ids = seen
    for sym in doc.get("symptoms", []) or []:
        for fid in (sym.get("families") if isinstance(sym, dict) else None) or []:
            if fid not in fam_ids:
                errs.append(f"症状「{sym.get('words') or sym.get('keywords') or ''}」引用了不存在的类别 {fid}")
    return errs


class Expert:
    def __init__(self, data_dir: str | Path, override: str | Path | None = None):
        self.data_dir = data_dir
        self.override = Path(override) if override else None  # the plant's own edited copy (local/expert.json)
        self.reload()

    def source_path(self) -> Path:
        if self.override and self.override.is_file():
            return self.override
        return data_file(self.data_dir, "expert/families.json")

    def reload(self) -> None:
        self.families = {}
        self._code_map = {}
        self._brand_map = {}  # (brand, code) -> family: same code means different things per brand
        self._symptoms = []
        path = self.source_path()
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("expert knowledge not loaded (%s): %s", path, exc)
            return
        for fam in doc.get("families", []):
            self.families[fam["id"]] = fam
            for c in fam.get("codes", []):
                self._code_map.setdefault(norm(c), fam["id"])
            for brand, codes in fam.get("brand_codes", {}).items():
                for c in codes:
                    self._brand_map.setdefault((brand, norm(c)), fam["id"])
        self._symptoms = doc.get("symptoms", [])
        log.info("expert knowledge: %d fault families", len(self.families))

    # --------------------------------------------------------------- classify
    def classify(self, codes: list[str], entries: list[dict], text: str = "", limit: int = 2) -> list[dict]:
        """Rank fault families for the query; returns the family dicts (best first)."""
        score: dict[str, float] = {}

        def add(fid: str, w: float) -> None:
            if fid in self.families:
                score[fid] = score.get(fid, 0.0) + w

        for c in codes:
            fid = self._code_map.get(norm(c))
            if fid:
                add(fid, 10)
        for e in entries:
            code = norm(e.get("code", ""))
            fid = self._brand_map.get((e.get("brand", ""), code))
            if fid:
                add(fid, 8)  # a brand-specific hit is the most reliable signal
            else:
                fid = self._code_map.get(code)
                if fid:
                    add(fid, 6)
            hay = f"{e.get('name', '')} {e.get('cause', '')}".lower()
            for fam in self.families.values():
                if any(k.lower() in hay for k in fam.get("keywords", [])):
                    add(fam["id"], 1.5)
        low = (text or "").lower()
        if low:
            for sym in self._symptoms:
                if any(k.lower() in low for k in sym["keywords"]):
                    for i, fid in enumerate(sym["families"]):
                        add(fid, 3 - i * 0.5)
            for fam in self.families.values():
                if any(k.lower() in low for k in fam.get("keywords", [])):
                    add(fam["id"], 2)
        ranked = sorted(score.items(), key=lambda kv: -kv[1])
        return [self.families[fid] for fid, _ in ranked[:limit]]

    # ----------------------------------------------------------------- render
    @staticmethod
    def for_prompt(fams: list[dict], compact: bool = False) -> str:
        """Checklist text for the LLM. compact=True keeps it short for small local models."""
        out = []
        for f in fams:
            causes = f["causes"][:4] if compact else f["causes"]
            lines = [f"【{f['title']}】", f"原理：{f['mechanism']}", "常见原因（按现场出现概率排序）及判断方法："]
            lines += [f"{i}. {c['c']}——{c['tell']}" for i, c in enumerate(causes, 1)]
            lines.append("建议排查顺序：" + "；".join(f"({i}){s}" for i, s in enumerate(f["steps"][:5 if compact else None], 1)))
            lines.append("不要这样做：" + "；".join(f["avoid"]))
            lines.append("遇到这种情况停止并联系厂家：" + f["stop"])
            if not compact and f.get("field"):
                lines.append("现场经验：" + "；".join(f["field"]))
            if f.get("ask"):
                lines.append("需要向用户追问（用户没说明时在回答最后提出）：" + "；".join(f["ask"][: 2 if compact else None]))
            out.append("\n".join(lines))
        return "\n\n".join(out)

    @staticmethod
    def for_user(fams: list[dict]) -> list[dict]:
        """Structured version for the web page and for the no-LLM answer."""
        return [
            {
                "id": f["id"],
                "title": f["title"],
                "mechanism": f["mechanism"],
                "causes": f["causes"],
                "steps": f["steps"],
                "avoid": f["avoid"],
                "stop": f["stop"],
                "ask": f.get("ask", []),
                "field": f.get("field", []),
            }
            for f in fams
        ]


_WORD = re.compile(r"\s+")


def one_line(text: str) -> str:
    return _WORD.sub(" ", text or "").strip()
