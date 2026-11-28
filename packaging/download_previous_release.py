"""Choose the immediate previous successful build as the OTA diff base.

The first onedir build after migrating from the old pipeline falls back to build-123.
Subsequent builds use the prior successful run's full installer artifact. If that
artifact has expired, make a full OTA instead of a delta against an obsolete commit.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath


WORKFLOW_PATH = ".github/workflows/build-release.yml"


class StripCrossHostAuthorizationRedirect(urllib.request.HTTPRedirectHandler):
    """Do not forward the GitHub Actions token to the signed artifact-storage host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            old_host = urllib.parse.urlsplit(req.full_url).netloc.lower()
            new_host = urllib.parse.urlsplit(newurl).netloc.lower()
            if old_host != new_host:
                redirected.remove_header("Authorization")
                redirected.unredirected_hdrs.pop("Authorization", None)
        return redirected


def _artifact_opener():
    return urllib.request.build_opener(StripCrossHostAuthorizationRedirect)


def json_get(url: str, token: str):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "bpq-ota-builder"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
        return json.load(response)


def select_previous_release(
    releases: list[dict], current: str, filename: str, baseline_tag: str = ""
) -> dict | None:
    """Select an explicitly pinned baseline or the newest published full release."""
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


def select_previous_build_run(
    runs: list[dict], current_run_id: int, branch: str, workflow_path: str = WORKFLOW_PATH
) -> dict | None:
    """Pick the newest successful push/dispatch from this branch and this workflow only."""
    eligible = [
        run for run in runs
        if int(run.get("id") or 0) < current_run_id
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and run.get("event") in ("push", "workflow_dispatch")
        and run.get("head_branch") == branch
        and run.get("path") == workflow_path
    ]
    eligible.sort(
        key=lambda run: (run.get("run_number", 0), run.get("run_started_at") or run.get("created_at") or ""),
        reverse=True,
    )
    return eligible[0] if eligible else None


def select_run_artifact(artifacts: list[dict], platform_name: str, run_number: int) -> dict | None:
    """Use the historical dedicated baseline if present; otherwise use the retained full installer artifact."""
    wanted = f"bpq-ota-baseline-{platform_name}-build-{run_number}"
    legacy = f"fault-assistant-{platform_name}-build-{run_number}"
    usable = [item for item in artifacts if not item.get("expired")]
    return next((item for item in usable if item.get("name") == wanted),
                next((item for item in usable if item.get("name") == legacy), None))


def download_artifact_member(
    repo_api: str, artifact: dict, token: str, filename: str, destination: Path
) -> None:
    """Download one full-installer file from an Actions artifact ZIP without extracting other paths."""
    artifact_id = artifact.get("id")
    if not artifact_id:
        raise RuntimeError("Selected OTA baseline artifact has no ID.")
    url = f"{repo_api}/actions/artifacts/{artifact_id}/zip"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "bpq-ota-builder",
    }
    request = urllib.request.Request(url, headers=headers)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bpq-ota-artifact-") as temp:
        archive = Path(temp) / "artifact.zip"
        with _artifact_opener().open(request, timeout=300) as response, archive.open("wb") as output:
            shutil.copyfileobj(response, output, length=1024 * 1024)
        with zipfile.ZipFile(archive) as package:
            matches = [
                info for info in package.infolist()
                if PurePosixPath(info.filename).name == filename
                and "test-baseline" not in PurePosixPath(info.filename).parts
                and not info.is_dir()
            ]
            if len(matches) != 1:
                raise RuntimeError(
                    f"Expected exactly one {filename!r} in artifact {artifact.get('name')!r}; found {len(matches)}."
                )
            with package.open(matches[0]) as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)


def list_runs(repo_api: str, token: str, branch: str) -> list[dict]:
    result: list[dict] = []
    page = 1
    branch_query = urllib.parse.urlencode({"branch": branch, "status": "completed", "per_page": 100})
    while True:
        runs = json_get(f"{repo_api}/actions/runs?{branch_query}&page={page}", token).get("workflow_runs", [])
        if not isinstance(runs, list):
            raise RuntimeError("GitHub returned an invalid workflow run list.")
        result.extend(runs)
        if len(runs) < 100:
            return result
        page += 1


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("windows-x64", "linux-x64"):
        raise SystemExit("usage: python packaging/download_previous_release.py windows-x64|linux-x64")
    repo = os.environ.get("GITHUB_REPOSITORY", "fengyeyingxiyang/bpq")
    current = os.environ.get("CURRENT_RELEASE_TAG", "")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
    platform_name = sys.argv[1]
    filename = (
        f"fault-assistant-{platform_name}.zip"
        if platform_name == "windows-x64"
        else f"fault-assistant-{platform_name}.tar.gz"
    )
    repo_api = f"https://api.github.com/repos/{repo}"
    baseline_dir = Path(os.environ.get(
        "OTA_BASE_DIR", str(Path(os.environ.get("RUNNER_TEMP", ".")) / "ota-base")
    ))
    baseline_dir.mkdir(parents=True, exist_ok=True)
    destination = baseline_dir / filename
    baseline_tag = os.environ.get("OTA_BASELINE_TAG", "").strip()
    branch = os.environ.get("OTA_BASELINE_BRANCH", "").strip()
    current_run_id = int(os.environ.get("GITHUB_RUN_ID", "0") or 0)

    # Use the last successful artifact from this branch. The first build has no such
    # artifact and uses build-123; expired/missing artifacts result in a full OTA,
    # never an incompatible delta against the stale build-123 commit.
    if token and branch and current_run_id:
        runs = list_runs(repo_api, token, branch)
        previous_run = select_previous_build_run(runs, current_run_id, branch)
        if previous_run:
            artifacts_data = json_get(
                f"{repo_api}/actions/runs/{previous_run['id']}/artifacts?per_page=100", token
            )
            artifact = select_run_artifact(
                artifacts_data.get("artifacts", []), platform_name, int(previous_run["run_number"])
            )
            if artifact:
                download_artifact_member(repo_api, artifact, token, filename, destination)
                print(
                    f"Downloaded previous successful build {previous_run['run_number']} "
                    f"({previous_run['head_sha'][:7]}): {destination} ({destination.stat().st_size} bytes)"
                )
                return 0
            print(
                f"Previous successful build {previous_run['run_number']} has no retained OTA baseline artifact; "
                "creating a full OTA to preserve compatibility."
            )
            return 0

    # Migration bootstrap: no successful build from this workflow/branch exists yet.
    releases = json_get(f"{repo_api}/releases?per_page=100", token)
    previous = select_previous_release(releases, current, filename, baseline_tag)
    if not previous:
        if baseline_tag:
            raise SystemExit(f"Requested OTA baseline {baseline_tag!r} has no {filename} asset.")
        print("No previous release asset found; creating a full bootstrap OTA.")
        return 0
    asset = next(a for a in previous["assets"] if a.get("name") == filename)
    request = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "bpq-ota-builder"})
    with urllib.request.urlopen(request, timeout=300) as response, destination.open("wb") as output:
        shutil.copyfileobj(response, output, length=1024 * 1024)
    print(f"Downloaded initial baseline {previous['tag_name']}: {destination} ({destination.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
