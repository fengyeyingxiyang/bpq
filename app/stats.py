"""Numbers for the admin statistics page, computed from the event log, the equipment history and the case entries."""
from __future__ import annotations

import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def build(events: list[dict], log: list[dict], devices: list[dict], entries: list[dict], days: int = 30, now: float | None = None) -> dict:
    now = now or time.time()
    days = max(1, min(days, 730))
    since = int(now - days * 86400)
    ev = [e for e in events if e.get("ts", 0) >= since]
    queries = [e for e in ev if e.get("k") == "query"]
    cases = [e for e in ev if e.get("k") == "case"]

    per_day: dict[str, dict] = {}
    for i in range(min(days, 90)):  # the daily chart never needs more than 90 bars
        d = (datetime.fromtimestamp(now) - timedelta(days=i)).strftime("%Y-%m-%d")
        per_day[d] = {"date": d, "queries": 0, "misses": 0, "cases": 0}
    for e in ev:
        row = per_day.get(_day(e["ts"]))
        if not row:
            continue
        if e["k"] == "query":
            row["queries"] += 1
            row["misses"] += 0 if e.get("ok", True) else 1
        elif e["k"] == "case":
            row["cases"] += 1

    def top(counter: Counter, n: int = 10) -> list[dict]:
        return [{"name": k, "n": v} for k, v in counter.most_common(n) if k]

    tag_of = {d["id"]: d["tag"] for d in devices}
    in_window = [r for r in log if r.get("ts", 0) >= since and r["eq"] in tag_of]
    dev_faults = Counter(tag_of[r["eq"]] for r in in_window)
    dev_queries = Counter(e["eq"] for e in queries if e.get("eq"))

    # same code twice or more on the same device: a repeat fault worth a root-cause look
    seen: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in in_window:
        if r.get("code"):
            seen[(tag_of[r["eq"]], r["code"].upper())].append(r)
    repeats = sorted(
        ({"tag": t, "code": c, "n": len(rs), "last": max(x["ts"] for x in rs), "causes": sorted({x["cause"] for x in rs if x["cause"]})[:3]} for (t, c), rs in seen.items() if len(rs) >= 2),
        key=lambda x: (-x["n"], -x["last"]),
    )[:10]

    flow_rows: dict[str, list[int]] = {}
    for e in ev:
        if e.get("k") == "flow" and e.get("code"):
            row = flow_rows.setdefault(e["code"], [0, 0])
            row[0] += 1
            row[1] += 1 if e.get("ok", True) else 0
    flows = sorted(({"id": k, "n": v[0], "helped": v[1]} for k, v in flow_rows.items()), key=lambda x: -x["n"])[:10]

    months: Counter = Counter(datetime.fromtimestamp(r["ts"]).strftime("%Y-%m") for r in log if r.get("ts", 0) >= now - 365 * 86400 and r["eq"] in tag_of)
    case_entries = [e for e in entries if e.get("case")]
    return {
        "days": days,
        "totals": {
            "queries": len(queries),
            "misses": sum(1 for e in queries if not e.get("ok", True)),
            "miss_rate": round(100 * sum(1 for e in queries if not e.get("ok", True)) / len(queries), 1) if queries else 0,
            "cases": len(cases),
            "faults_logged": len(in_window),
            "devices": len(devices),
            "cases_total": len(case_entries),
            "cases_pending": sum(1 for e in case_entries if e.get("pending")),
        },
        "per_day": sorted(per_day.values(), key=lambda r: r["date"]),
        "top_codes": top(Counter(e["code"] for e in queries if e.get("code"))),
        "top_series": top(Counter(e["series"] for e in queries if e.get("series"))),
        "top_devices": [{"name": t, "n": n, "queries": dev_queries.get(t, 0)} for t, n in dev_faults.most_common(10)],
        "queried_devices": top(dev_queries),
        "repeats": repeats,
        "flows": flows,
        "faults_by_month": [{"month": m, "n": n} for m, n in sorted(months.items())],
    }
