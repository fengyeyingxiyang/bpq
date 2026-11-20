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


class Plans:
    def __init__(self, data_dir: str | Path):
        self.plans: dict[str, dict] = {}
        self.generic: dict = {}
        path = data_file(data_dir, "plans/plans.json")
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
