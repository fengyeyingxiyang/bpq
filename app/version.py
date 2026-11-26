"""Version of the running program. The release workflow writes app/build_info.json before building; a plain
source checkout has none and reports "dev"."""
from __future__ import annotations

import json
from functools import lru_cache

from .config import BUNDLE_DIR

PATH = BUNDLE_DIR / "app" / "build_info.json"


@lru_cache(maxsize=1)
def info() -> dict:
    """{"version": "build-45" | "v1.2.0" | "dev", "build": "45", "commit": "abc1234", "date": "2026-11-25", "ref": "..."}"""
    try:
        raw = json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    out = {k: str(raw.get(k) or "")[:40] for k in ("version", "build", "commit", "date", "ref")}
    if not out["version"]:
        out["version"] = f"build-{out['build']}" if out["build"] else "dev"
    return out


def label() -> str:
    """Short text for page footers: 版本 build-45 (abc1234, 2026-11-25)."""
    i = info()
    extra = ", ".join(x for x in (i["commit"], i["date"]) if x)
    return f"{i['version']}" + (f"（{extra}）" if extra else "")
