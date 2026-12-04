"""Resolve the stable GitHub Release tag for an explicit publish commit or tag event."""
from __future__ import annotations

import os
import re
from pathlib import Path


VERSION_RE = re.compile(r"[vV]?(\d+)\.(\d{1,3})")
TAG_RE = re.compile(r"v\d+\.\d+")


def resolve_tag(ref: str, ref_name: str, last_successful_version: str) -> str:
    """Use a pushed v* tag, or advance the last successful product version by one patch."""
    if ref.startswith("refs/tags/v"):
        tag = (ref_name or "").strip()
    else:
        match = VERSION_RE.fullmatch(str(last_successful_version or "").strip())
        if not match:
            raise ValueError(f"Invalid product version: {last_successful_version!r}")
        tag = f"v{int(match.group(1))}.{int(match.group(2)) + 1:02d}"
    if not TAG_RE.fullmatch(tag):
        raise ValueError(f"Invalid release tag: {tag!r}")
    return tag


def main() -> int:
    ref = os.environ.get("GITHUB_REF", "")
    ref_name = os.environ.get("GITHUB_REF_NAME", "")
    version_file = Path("app/last_successful_version.txt")
    version = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else ""
    print(f"tag_name={resolve_tag(ref, ref_name, version)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
