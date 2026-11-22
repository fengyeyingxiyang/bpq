"""Which devices deserve attention first, with the reasons in plain words.

A simple additive score from things the plant already records: faults logged on the device (recent ones count
double), the same code coming back, the gaps between faults getting shorter, a service that is overdue, and how
often people looked the device up. No learning and no secrets: every point can be explained to the person who reads it.
"""
from __future__ import annotations

import time
from collections import Counter

from .equipment import Equipment

DAY = 86400
HIGH, MID = 10, 5


def level(score: float) -> str:
    return "高" if score >= HIGH else "中" if score >= MID else "低"


def rank(devices: list[dict], log: list[dict], events: list[dict], now: float | None = None) -> list[dict]:
    now = now or time.time()
    by_dev: dict[str, list[dict]] = {}
    for r in log:
        by_dev.setdefault(r["eq"], []).append(r)
    q30: Counter = Counter(e.get("eq", "") for e in events if e.get("k") == "query" and e.get("ts", 0) >= now - 30 * DAY and e.get("eq"))
    out = []
    for d in devices:
        rows = sorted(by_dev.get(d["id"], []), key=lambda r: r["ts"])
        score, why = 0.0, []
        f30 = [r for r in rows if r["ts"] >= now - 30 * DAY]
        f90 = [r for r in rows if r["ts"] >= now - 90 * DAY]
        if f90:
            score += 2 * min(len(f30), 6) + min(len(f90) - len(f30), 6)
            why.append(f"最近 30 天故障 {len(f30)} 次，90 天 {len(f90)} 次")
        codes = Counter(r["code"].upper() for r in f90 if r.get("code"))
        reps = [(c, n) for c, n in codes.most_common() if n >= 2]
        if reps:
            score += min(9, sum(3 * (n - 1) for _, n in reps))
            why.append("同一故障反复出现：" + "、".join(f"{c} {n} 次" for c, n in reps[:3]))
        recent = [r for r in rows if r["ts"] >= now - 180 * DAY]
        if len(recent) >= 4:  # three gaps are needed before "shorter" means anything
            gaps = [(b["ts"] - a["ts"]) / DAY for a, b in zip(recent, recent[1:])]
            prev = sum(gaps[:-1]) / len(gaps[:-1])
            if prev >= 2 and gaps[-1] < 0.5 * prev:
                score += 4
                why.append(f"故障间隔在缩短：最近一次只隔 {gaps[-1]:.0f} 天，之前平均 {prev:.0f} 天")
        if rows and rows[-1]["ts"] >= now - 7 * DAY:
            score += 2
            why.append("7 天内刚出过故障")
        info = Equipment.due_info(d, now)
        if info and info["days_left"] < 0:
            score += 3 + min(3.0, -info["days_left"] / 10)
            why.append(f"保养已超期 {-info['days_left']} 天")
        elif info and info["days_left"] <= 7:
            score += 1
            why.append(f"保养 {info['days_left']} 天内到期")
        q = q30.get(d["tag"], 0)
        if q >= 3:
            score += min(3, q // 3)
            why.append(f"最近 30 天被查询 {q} 次")
        if score > 0:
            out.append({"id": d["id"], "tag": d["tag"], "name": d.get("name", ""), "location": d.get("location", ""), "score": round(score, 1), "level": level(score), "reasons": why})
    return sorted(out, key=lambda x: -x["score"])
