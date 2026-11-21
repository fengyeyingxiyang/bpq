"""Retrofit plans: template-based step-by-step methods for typical modification requests.

The templates (data/plans/plans.json) are written once by people who know the work; the program only matches
the user's wording to a template and hands it out. A language model, when one is configured, tailors the
template to the user's equipment — it never replaces it, so the page works without any model.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from .config import data_file

log = logging.getLogger("plans")

# sections a small local model gets (the rest is shown to the user from the template anyway)
SMALL_KEEP = ("方案思路", "参数设置", "调试步骤", "常见问题")


def validate(doc) -> list[str]:
    """Problems that would break the page (empty list = fine)."""
    errs: list[str] = []
    if not isinstance(doc, dict) or not isinstance(doc.get("plans"), list) or not doc["plans"]:
        return ["最外层必须是 {\"plans\": [ ... ]}，且至少有一个方案"]
    seen: set[str] = set()
    for i, p in enumerate(doc["plans"], 1):
        tag = f"第 {i} 个方案"
        if not isinstance(p, dict):
            errs.append(f"{tag}不是对象")
            continue
        tag = f"方案「{p.get('title') or p.get('id') or i}」"
        for k in ("id", "title", "summary"):
            if not str(p.get(k, "")).strip():
                errs.append(f"{tag}缺少 {k}")
        if p.get("id") in seen:
            errs.append(f"{tag}的 id 重复：{p.get('id')}")
        seen.add(p.get("id"))
        if not isinstance(p.get("keywords"), list) or not p["keywords"]:
            errs.append(f"{tag}需要 keywords（用来匹配用户的描述）")
        secs = p.get("sections")
        if not isinstance(secs, list) or not secs:
            errs.append(f"{tag}需要 sections")
        else:
            for s in secs:
                if not isinstance(s, dict) or not s.get("title") or not isinstance(s.get("items"), list):
                    errs.append(f"{tag}的 sections 每项需要 title 和 items 列表")
                    break
    return errs


class Plans:
    def __init__(self, data_dir: str | Path, override: str | Path | None = None):
        self.data_dir = data_dir
        self.override = Path(override) if override else None  # the plant's own edited copy (local/plans.json)
        self.reload()

    def source_path(self) -> Path:
        if self.override and self.override.is_file():
            return self.override
        return data_file(self.data_dir, "plans/plans.json")

    def reload(self) -> None:
        self.plans = {}
        self.generic = {}
        path = self.source_path()
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("retrofit plans not loaded (%s): %s", path, exc)
            return
        for p in doc.get("plans", []):
            self.plans[p["id"]] = p
        self.generic = doc.get("generic", {})
        log.info("retrofit plans: %d templates", len(self.plans))

    def match(self, text: str, limit: int = 2) -> list[tuple[dict, float]]:
        """Templates ranked by how much of their wording appears in the request (longer words count more)."""
        low = (text or "").lower()
        scored: list[tuple[dict, float]] = []
        for p in self.plans.values():
            score = sum(min(len(k), 6) for k in p.get("keywords", []) if k.lower() in low)
            if score > 0:
                scored.append((p, float(score)))
        scored.sort(key=lambda t: -t[1])
        if not scored:
            return []
        best = scored[0][1]
        return [t for t in scored if t[1] >= max(2.0, best * 0.5)][:limit]

    @staticmethod
    def for_prompt(plan: dict, compact: bool = False) -> str:
        lines = [f"【{plan['title']}】", f"概述：{plan['summary']}", "需要向用户确认的信息：" + "；".join(plan.get("confirm", []))]
        for sec in plan["sections"]:
            if compact and not any(sec["title"].startswith(k) for k in SMALL_KEEP):
                continue
            items = sec["items"][: 6 if compact else None]
            lines.append(f"## {sec['title']}")
            lines += [f"- {t}" for t in items]
        lines.append("安全提示：" + "；".join(plan.get("safety", [])))
        return "\n".join(lines)

    @staticmethod
    def for_user(plan: dict) -> dict:
        return {
            "id": plan["id"],
            "title": plan["title"],
            "category": plan.get("category", ""),
            "summary": plan["summary"],
            "confirm": plan.get("confirm", []),
            "sections": plan["sections"],
            "safety": plan.get("safety", []),
        }
