"""Version of the running program. The release workflow writes app/build_info.json before building; a plain
source checkout has none and reports "dev"."""
from __future__ import annotations

import json
import re
from functools import lru_cache

from .config import BUNDLE_DIR

BASE_VERSION = "V1.01"
PATH = BUNDLE_DIR / "app" / "build_info.json"


@lru_cache(maxsize=1)
def info() -> dict:
    """Return the user-facing Vmajor.minor version and internal build metadata."""
    try:
        raw = json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    out = {k: str(raw.get(k) or "")[:40] for k in ("version", "build", "commit", "date", "ref")}
    match = re.fullmatch(r"[vV]?(\d+)\.(\d+)(?:\.\d+)?", out["version"])
    if match:
        out["version"] = f"V{int(match.group(1))}.{int(match.group(2)):02d}"
    elif not out["version"] or out["version"].startswith("build-") or out["version"] == "dev":
        out["version"] = BASE_VERSION
    return out


def label() -> str:
    """User-facing page label: V1.01. Build/commit/date remain internal for OTA validation."""
    return info()["version"]
