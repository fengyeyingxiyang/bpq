"""Download the previous full release as a file-diff baseline in CI."""
from __future__ import annotations
import json
import os
import sys
import urllib.request
from pathlib import Path

def json_get(url: str, token: str):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "bpq-ota-builder"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
        return json.load(r)

def select_previous_release(
    releases: list[dict], current: str, filename: str, baseline_tag: str = ""
) -> dict | None:
    """Select an explicitly pinned baseline, or the newest published full release."""
    eligible = [
        release for release in releases
        if not release.get("draft")
        and release.get("tag_name") != current
        and any(asset.get("name") == filename for asset in release.get("assets", []))
    ]
    if baseline_tag:
        return next((release for release in eligible if release.get("tag_name") == baseline_tag), None)
    eligible.sort(
        key=lambda release: release.get("published_at") or release.get("created_at") or "",
        reverse=True,
    )
    return eligible[0] if eligible else None


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("windows-x64", "linux-x64"):
        raise SystemExit("usage: python packaging/download_previous_release.py windows-x64|linux-x64")
    repo = os.environ.get("GITHUB_REPOSITORY", "fengyeyingxiyang/bpq")
    current = os.environ.get("CURRENT_RELEASE_TAG", "")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
    platform_name = sys.argv[1]
    filename = f"fault-assistant-{platform_name}.zip" if platform_name == "windows-x64" else f"fault-assistant-{platform_name}.tar.gz"
    releases = json_get(f"https://api.github.com/repos/{repo}/releases?per_page=100", token)
    baseline_tag = os.environ.get("OTA_BASELINE_TAG", "").strip()
    previous = select_previous_release(releases, current, filename, baseline_tag)
    if not previous:
        if baseline_tag:
            raise SystemExit(f"Requested OTA baseline {baseline_tag!r} has no {filename} asset.")
        print("No previous release asset found; creating a full bootstrap OTA.")
        return 0
    asset = next(a for a in previous["assets"] if a.get("name") == filename)
    dest_dir = Path(os.environ.get("OTA_BASE_DIR", str(Path(os.environ.get("RUNNER_TEMP", ".")) / "ota-base")))
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    req = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "bpq-ota-builder"})
    with urllib.request.urlopen(req, timeout=300) as response, dest.open("wb") as output:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
    print(f"Downloaded baseline {previous['tag_name']}: {dest} ({dest.stat().st_size} bytes)")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
