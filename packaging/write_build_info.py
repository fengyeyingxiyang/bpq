"""Write app/build_info.json from the CI environment (GITHUB_RUN_NUMBER, GITHUB_SHA, GITHUB_REF...).
usage: python packaging/write_build_info.py   — run before PyInstaller / docker build."""
import datetime
import json
import os
from pathlib import Path

ref = os.environ.get("GITHUB_REF", "")
build = os.environ.get("GITHUB_RUN_NUMBER", "")
tag = ref.removeprefix("refs/tags/") if ref.startswith("refs/tags/") else ""
info = {
    "version": tag or (f"build-{build}" if build else "dev"),
    "build": build,
    "commit": os.environ.get("GITHUB_SHA", "")[:7],
    "date": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"),
    "ref": ref.removeprefix("refs/heads/"),
}
out = Path(__file__).resolve().parent.parent / "app" / "build_info.json"
out.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("build info:", info)
