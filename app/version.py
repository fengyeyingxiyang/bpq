"""Version of the running program. The release workflow writes app/build_info.json before building; a plain
source checkout has none and reports "dev"."""
from __future__ import annotations

import json
import re
from functools import lru_cache

from .config import BUNDLE_DIR

BASE_VERSION = "V1.01"
# build-119 is the last build kept on V1.01. Each subsequent CI build increments
# the public patch counter once; a rerun keeps the same run number and version.
VERSION_BUILD_ANCHOR = 119


def version_for_build(build: str | int | None, base_version: str = BASE_VERSION,
                      anchor: int = VERSION_BUILD_ANCHOR) -> str:
    """Return the public version for a CI build while keeping the major part fixed."""
    match = re.fullmatch(r"[vV]?(\d+)\.(\d+)", str(base_version).strip())
    if not match:
        return BASE_VERSION
    try:
        build_number = int(str(build).strip())
    except (TypeError, ValueError):
        return f"V{int(match.group(1))}.{int(match.group(2)):02d}"
    increment = max(0, build_number - int(anchor))
    return f"V{int(match.group(1))}.{int(match.group(2)) + increment:02d}"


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
