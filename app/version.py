"""Version metadata for runtime display and OTA compatibility checks."""
from __future__ import annotations

import json
import re
from functools import lru_cache

from .config import BUNDLE_DIR

# Minimum product version accepted by this onedir OTA update path.
BASE_VERSION = "V1.01"


def next_patch_version(current: str) -> str:
    """Increment the patch number based on the last fully successful build."""
    match = re.fullmatch(r"[vV]?(\d+)\.(\d{1,3})", str(current or "").strip())
    if not match:
        raise ValueError(f"invalid product version: {current!r}")
    return f"V{int(match.group(1))}.{int(match.group(2)) + 1:02d}"


PATH = BUNDLE_DIR / "app" / "build_info.json"


@lru_cache(maxsize=1)
def info() -> dict:
    """Return the user-facing version and internal build metadata."""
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
    """User-facing page label contains the product version only."""
    return info()["version"]
