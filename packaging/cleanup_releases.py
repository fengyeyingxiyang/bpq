"""Clean obsolete Releases and old BPQ Actions artifacts without losing OTA baselines."""
from __future__ import annotations
import json
import os
import re
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

KEEP_TAG = "build-123"
OBSOLETE_ASSET = "fault-assistant-ota-windows-x64-build106.zip"
DEFAULT_ARTIFACT_MAX_MB = 400
DEFAULT_ARTIFACT_TARGET_MB = 300
BPQ_ARTIFACT = re.compile(r"^(bpq-ota-baseline|fault-assistant-ota-full|fault-assistant-ota|fault-assistant)-(linux-x64|windows-x64)-build-(\d+)$")


def cleanup_plan(releases: list[dict], keep_tag: str = KEEP_TAG) -> tuple[dict, list[dict], list[dict]]:
    keep = [item for item in releases if item.get("tag_name") == keep_tag]
    if len(keep) != 1:
        raise RuntimeError(f"Expected exactly one protected release {keep_tag!r}; found {len(keep)}. Nothing deleted.")
    protected = keep[0]
    old_releases = [item for item in releases if item.get("tag_name") != keep_tag]
    old_assets = [a for a in protected.get("assets", []) if a.get("name") == OBSOLETE_ASSET]
    return protected, old_releases, old_assets


def artifact_cleanup_plan(artifacts: list[dict], max_bytes: int = DEFAULT_ARTIFACT_MAX_MB * 1024 * 1024,
                         target_bytes: int = DEFAULT_ARTIFACT_TARGET_MB * 1024 * 1024) -> tuple[list[dict], int]:
    """Pick oldest BPQ Actions artifacts, retaining latest family/platform artifacts for every branch."""
    if max_bytes <= 0 or target_bytes < 0 or target_bytes >= max_bytes:
        raise ValueError("artifact cleanup limits must satisfy 0 <= target < max")
    managed = []
    for artifact in artifacts:
        if artifact.get("expired"):
            continue
        match = BPQ_ARTIFACT.fullmatch(str(artifact.get("name") or ""))
        if not match:
            continue
        family, platform_name, run_number = match.groups()
        branch = str((artifact.get("workflow_run") or {}).get("head_branch") or "unknown")
        item = dict(artifact)
        item["_bpq_key"] = (branch, family, platform_name)
        item["_bpq_run"] = int(run_number)
        managed.append(item)
    total_bytes = sum(max(0, int(a.get("size_in_bytes") or 0)) for a in managed)
    if total_bytes <= max_bytes:
        return [], total_bytes
    newest = {}
    for artifact in managed:
        key = artifact["_bpq_key"]
        previous = newest.get(key)
        order = (artifact["_bpq_run"], str(artifact.get("created_at") or ""))
        prev_order = (previous["_bpq_run"], str(previous.get("created_at") or "")) if previous else None
        if previous is None or order > prev_order:
            newest[key] = artifact
    protected_ids = {a.get("id") for a in newest.values()}
    candidates = sorted((a for a in managed if a.get("id") not in protected_ids),
                        key=lambda a: (str(a.get("created_at") or ""), int(a.get("id") or 0)))
    selected, remaining = [], total_bytes
    for artifact in candidates:
        if remaining <= target_bytes:
            break
        selected.append(artifact)
        remaining -= max(0, int(artifact.get("size_in_bytes") or 0))
    return selected, total_bytes


def request_json(url: str, token: str, method: str = "GET"):
    req = Request(url, data=b"" if method == "DELETE" else None, method=method, headers={
        "Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
        "User-Agent": "bpq-release-cleanup", "X-GitHub-Api-Version": "2022-11-28",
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


def list_artifacts(base: str, token: str) -> list[dict]:
    result, page = [], 1
    while True:
        response = request_json(f"{base}/actions/artifacts?per_page=100&page={page}", token)
        if not isinstance(response, dict) or not isinstance(response.get("artifacts"), list):
            raise RuntimeError("Unexpected GitHub Actions artifacts API response")
        batch = response["artifacts"]
        result.extend(batch)
        if len(batch) < 100:
            return result
        page += 1


def cleanup_old_artifacts(base: str, token: str) -> tuple[int, int]:
    max_mb = int(os.environ.get("BPQ_ARTIFACT_MAX_MB", DEFAULT_ARTIFACT_MAX_MB))
    target_mb = int(os.environ.get("BPQ_ARTIFACT_TARGET_MB", DEFAULT_ARTIFACT_TARGET_MB))
    selected, total = artifact_cleanup_plan(list_artifacts(base, token), max_mb * 1024 * 1024, target_mb * 1024 * 1024)
    print(f"BPQ Actions artifact storage: {total / 1048576:.1f} MB (threshold {max_mb} MB, target {target_mb} MB).")
    if not selected:
        print("No old BPQ Actions artifacts need deletion.")
        return 0, total
    freed = 0
    for artifact in selected:
        request_json(f"{base}/actions/artifacts/{artifact['id']}", token, "DELETE")
        size = max(0, int(artifact.get("size_in_bytes") or 0))
        freed += size
        print(f"Deleted oldest artifact {artifact.get('name')} ({size / 1048576:.1f} MB, id={artifact['id']}).")
    print(f"Deleted {len(selected)} old artifacts; released approximately {freed / 1048576:.1f} MB.")
    return len(selected), total - freed


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "fengyeyingxiyang/bpq")
    if not token:
        raise SystemExit("GH_TOKEN missing; refusing to delete releases or artifacts.")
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
    cleanup_old_artifacts(base, token)
    print(f"Kept {protected['tag_name']}; deleted {len(old_releases)} releases and {len(old_assets)} obsolete assets.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
