"""Delete obsolete Releases while retaining build-123 as the rollback/OTA baseline."""
from __future__ import annotations

import json
import os
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

KEEP_TAG = "build-123"
OBSOLETE_ASSET = "fault-assistant-ota-windows-x64-build106.zip"


def cleanup_plan(releases: list[dict], keep_tag: str = KEEP_TAG) -> tuple[dict, list[dict], list[dict]]:
    keep = [item for item in releases if item.get("tag_name") == keep_tag]
    if len(keep) != 1:
        raise RuntimeError(f"Expected exactly one protected release {keep_tag!r}; found {len(keep)}. Nothing deleted.")
    protected = keep[0]
    old_releases = [item for item in releases if item.get("tag_name") != keep_tag]
    old_assets = [a for a in protected.get("assets", []) if a.get("name") == OBSOLETE_ASSET]
    return protected, old_releases, old_assets


def request_json(url: str, token: str, method: str = "GET"):
    req = Request(url, data=b"" if method == "DELETE" else None, method=method, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "bpq-release-cleanup",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        with urlopen(req, timeout=45) as response:
            data = response.read()
    except HTTPError as exc:
        if method == "DELETE" and exc.code == 404:
            return None
        raise
    return json.loads(data.decode("utf-8")) if data else None


def list_releases(base: str, token: str) -> list[dict]:
    result, page = [], 1
    while True:
        batch = request_json(f"{base}/releases?per_page=100&page={page}", token)
        if not isinstance(batch, list):
            raise RuntimeError("Unexpected GitHub Releases API response")
        result.extend(batch)
        if len(batch) < 100:
            return result
        page += 1


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "fengyeyingxiyang/bpq")
    if not token:
        raise SystemExit("GH_TOKEN missing; refusing to delete releases.")
    base = f"https://api.github.com/repos/{repo}"
    releases = list_releases(base, token)
    protected, old_releases, old_assets = cleanup_plan(releases)
    for asset in old_assets:
        request_json(f"{base}/releases/assets/{asset['id']}", token, "DELETE")
        print(f"Deleted asset {asset['name']}")
    for release in old_releases:
        request_json(f"{base}/releases/{release['id']}", token, "DELETE")
        print(f"Deleted Release {release.get('tag_name')}")
        if release.get("tag_name"):
            request_json(f"{base}/git/refs/tags/{quote(release['tag_name'], safe='')}", token, "DELETE")
            print(f"Deleted tag {release['tag_name']}")
    print(f"Kept {protected['tag_name']}; deleted {len(old_releases)} releases and {len(old_assets)} obsolete assets.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
