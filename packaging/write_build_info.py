"""Write app/build_info.json from the CI environment (GITHUB_RUN_NUMBER, GITHUB_SHA, GITHUB_REF...).
usage: python packaging/write_build_info.py   — run before PyInstaller."""
import datetime
import json
import os
import sys
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.version import BASE_VERSION, next_patch_version

ref = os.environ.get("GITHUB_REF", "")
build = os.environ.get("GITHUB_RUN_NUMBER", "")
tag = ref.removeprefix("refs/tags/") if ref.startswith("refs/tags/") else ""
match = re.fullmatch(r"[vV](\d+)\.(\d+)(?:\.\d+)?", tag)
if match:
    release_version = f"V{int(match.group(1))}.{int(match.group(2)):02d}"
else:
    state_path = ROOT / "app" / "last_successful_version.txt"
    previous_version = state_path.read_text(encoding="utf-8").strip() if state_path.is_file() else BASE_VERSION
    release_version = next_patch_version(previous_version)
info = {
    "version": release_version,
    "build": build,
    "commit": os.environ.get("GITHUB_SHA", "")[:7],
    "date": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"),
    "ref": ref.removeprefix("refs/heads/"),
}
out = ROOT / "app" / "build_info.json"
out.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("build info:", info)

