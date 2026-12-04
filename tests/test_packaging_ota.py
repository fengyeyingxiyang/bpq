import importlib.util
import os
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "packaging" / "make_ota.py"
_SPEC = importlib.util.spec_from_file_location("bpq_make_ota", _MODULE_PATH)
make_ota = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(make_ota)


def _write_bundle(root: Path, platform_name: str, commit: str, files: dict[str, bytes]):
    root.mkdir(parents=True, exist_ok=True)
    executable = "fault-assistant.exe" if platform_name == "windows-x64" else "fault-assistant"
    (root / executable).write_bytes(b"executable-" + commit.encode())
    info = root / "_internal" / "app" / "build_info.json"
    info.parent.mkdir(parents=True)
    info.write_text(json.dumps({
        "version": "V1.01", "build": commit, "commit": commit,
        "date": "2026-11-28", "ref": "test"
    }), encoding="utf-8")
    for name, raw in files.items():
        target = root / "_internal" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)


def _archive_bundle(root: Path, archive: Path, platform_name: str):
    prefix = f"fault-assistant-{platform_name}"
    if platform_name == "windows-x64":
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for item in root.rglob("*"):
                if item.is_file():
                    z.write(item, (Path(prefix) / item.relative_to(root)).as_posix())
    else:
        with tarfile.open(archive, "w:gz") as t:
            t.add(root, arcname=prefix)


@pytest.mark.parametrize("platform_name", ["windows-x64", "linux-x64"])
def test_builder_includes_only_changed_files_and_deletes(tmp_path, monkeypatch, platform_name):
    current = tmp_path / "current"
    base = tmp_path / "base"
    dist = tmp_path / "dist"
    (dist / "release").mkdir(parents=True)
    _write_bundle(base, platform_name, "base123", {
        "app/unchanged.py": b"same",
        "app/changed.py": b"old",
        "app/removed.py": b"remove-me",
    })
    _write_bundle(current, platform_name, "new1234", {
        "app/unchanged.py": b"same",
        "app/changed.py": b"new",
        "app/added.py": b"added",
    })
    baseline = tmp_path / ("baseline.zip" if platform_name == "windows-x64" else "baseline.tar.gz")
    _archive_bundle(base, baseline, platform_name)
    helper_name = "ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh"
    (tmp_path / helper_name).write_text("helper", encoding="utf-8")

    monkeypatch.setattr(make_ota, "ROOT", tmp_path)
    monkeypatch.setattr(make_ota, "BUNDLE", current)
    monkeypatch.setattr(make_ota, "DIST", dist)
    output = make_ota.build(platform_name, baseline)

    if platform_name == "windows-x64":
        with zipfile.ZipFile(output) as z:
            manifest = json.loads(z.read("manifest.json"))
            payload_names = {n[len("payload/"):] for n in z.namelist() if n.startswith("payload/")}
    else:
        with tarfile.open(output, "r:gz") as t:
            manifest = json.load(t.extractfile("manifest.json"))
            payload_names = {n[len("payload/"):] for n in t.getnames() if n.startswith("payload/")}
    assert manifest["full_update"] is False
    assert manifest["base_commit"] == "base123"
    assert set(manifest["files"]) == payload_names
    assert "_internal/app/changed.py" in payload_names
    assert "_internal/app/added.py" in payload_names
    assert "_internal/app/unchanged.py" not in payload_names
    assert "_internal/app/removed.py" in manifest["deletes"]



@pytest.mark.parametrize("platform_name", ["windows-x64", "linux-x64"])
def test_builder_normalizes_empty_package_marker_files_for_legacy_ota(tmp_path, monkeypatch, platform_name):
    current = tmp_path / "current"
    dist = tmp_path / "dist"
    (dist / "release").mkdir(parents=True)
    _write_bundle(current, platform_name, "empty123", {
        "certifi/py.typed": b"",
        "setuptools/_vendor/importlib_metadata-8.7.1.dist-info/REQUESTED": b"",
    })
    helper_name = "ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh"
    (tmp_path / helper_name).write_text("helper", encoding="utf-8")

    monkeypatch.setattr(make_ota, "ROOT", tmp_path)
    monkeypatch.setattr(make_ota, "BUNDLE", current)
    monkeypatch.setattr(make_ota, "DIST", dist)
    output = make_ota.build(platform_name, None, force_full=True)

    if platform_name == "windows-x64":
        with zipfile.ZipFile(output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            marker_bytes = {
                "certifi/py.typed": archive.read("payload/_internal/certifi/py.typed"),
                "setuptools/_vendor/importlib_metadata-8.7.1.dist-info/REQUESTED": archive.read(
                    "payload/_internal/setuptools/_vendor/importlib_metadata-8.7.1.dist-info/REQUESTED"
                ),
            }
    else:
        with tarfile.open(output, "r:gz") as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            marker_bytes = {
                "certifi/py.typed": archive.extractfile("payload/_internal/certifi/py.typed").read(),
                "setuptools/_vendor/importlib_metadata-8.7.1.dist-info/REQUESTED": archive.extractfile(
                    "payload/_internal/setuptools/_vendor/importlib_metadata-8.7.1.dist-info/REQUESTED"
                ).read(),
            }

    markers = {
        "_internal/certifi/py.typed": "certifi/py.typed",
        "_internal/setuptools/_vendor/importlib_metadata-8.7.1.dist-info/REQUESTED":
            "setuptools/_vendor/importlib_metadata-8.7.1.dist-info/REQUESTED",
    }
    for runtime_name, payload_name in markers.items():
        assert manifest["files"][runtime_name]["size"] == 1
        assert marker_bytes[payload_name] == b"\n"
    # Older installed validators reject any zero-byte manifest entry.
    assert all(metadata["size"] >= 1 for metadata in manifest["files"].values())

    from app.routes_upgrade import validate_ota_archive
    checked = validate_ota_archive(output, platform_name, "V1.01")
    assert checked["full_update"] is True


@pytest.mark.parametrize("platform_name", ["windows-x64", "linux-x64"])
def test_builder_fails_closed_on_unhandled_zero_byte_runtime_file(tmp_path, monkeypatch, platform_name):
    current = tmp_path / "current"
    dist = tmp_path / "dist"
    (dist / "release").mkdir(parents=True)
    _write_bundle(current, platform_name, "empty123", {"app/unknown.empty": b""})
    helper_name = "ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh"
    (tmp_path / helper_name).write_text("helper", encoding="utf-8")

    monkeypatch.setattr(make_ota, "ROOT", tmp_path)
    monkeypatch.setattr(make_ota, "BUNDLE", current)
    monkeypatch.setattr(make_ota, "DIST", dist)
    with pytest.raises(RuntimeError, match="unhandled zero-byte runtime files"):
        make_ota.build(platform_name, None, force_full=True)



def test_previous_release_selection_uses_newest_release_not_api_list_order():
    downloader_path = Path(__file__).resolve().parents[1] / "packaging" / "download_previous_release.py"
    spec = importlib.util.spec_from_file_location("bpq_download_previous_release", downloader_path)
    downloader = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(downloader)

    filename = "fault-assistant-windows-x64.zip"
    releases = [
        {"tag_name": "build-3", "created_at": "2026-11-28T01:00:00Z", "assets": [{"name": filename}]},
        {"tag_name": "build-16", "created_at": "2026-11-28T07:00:00Z", "assets": [{"name": filename}]},
        {"tag_name": "build-92", "created_at": "2026-11-28T09:00:00Z", "assets": [{"name": filename}]},
        {"tag_name": "build-93", "created_at": "2026-11-28T10:00:00Z", "assets": [{"name": filename}]},
        {"tag_name": "draft-newer", "draft": True, "created_at": "2026-11-28T11:00:00Z", "assets": [{"name": filename}]},
    ]

    previous = downloader.select_previous_release(releases, "build-93", filename)
    assert previous["tag_name"] == "build-92"


def _load_previous_release_downloader():
    path = Path(__file__).resolve().parents[1] / "packaging" / "download_previous_release.py"
    spec = importlib.util.spec_from_file_location("bpq_download_previous_release_extra", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_previous_build_selection_ignores_failed_other_branch_and_other_workflow_runs():
    downloader = _load_previous_release_downloader()
    runs = [
        {
            "id": 300, "run_number": 3, "status": "in_progress", "conclusion": None,
            "event": "push", "head_branch": "codex/menu-ota-v101",
            "path": ".github/workflows/build-release.yml", "created_at": "2026-11-28T12:00:00Z",
        },
        {
            "id": 299, "run_number": 2, "status": "completed", "conclusion": "failure",
            "event": "push", "head_branch": "codex/menu-ota-v101",
            "path": ".github/workflows/build-release.yml", "created_at": "2026-11-28T11:00:00Z",
        },
        {
            "id": 298, "run_number": 8, "status": "completed", "conclusion": "success",
            "event": "push", "head_branch": "feature/other",
            "path": ".github/workflows/build-release.yml", "created_at": "2026-11-28T10:00:00Z",
        },
        {
            "id": 297, "run_number": 150, "status": "completed", "conclusion": "success",
            "event": "push", "head_branch": "codex/menu-ota-v101",
            "path": ".github/workflows/tests.yml", "created_at": "2026-11-28T09:00:00Z",
        },
        {
            "id": 296, "run_number": 1, "status": "completed", "conclusion": "success",
            "event": "push", "head_branch": "codex/menu-ota-v101",
            "path": ".github/workflows/build-release.yml", "created_at": "2026-11-28T08:00:00Z",
        },
    ]
    previous = downloader.select_previous_build_run(
        runs, current_run_id=300, branch="codex/menu-ota-v101"
    )
    assert previous["id"] == 296
    assert previous["run_number"] == 1


def test_release_tag_resolution_uses_previous_successful_version_and_tag_events():
    path = Path(__file__).resolve().parents[1] / "packaging" / "resolve_release_tag.py"
    spec = importlib.util.spec_from_file_location("bpq_resolve_release_tag", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    assert module.resolve_tag(
        "refs/heads/codex/menu-ota-v101", "codex/menu-ota-v101", "V1.94"
    ) == "v1.95"
    assert module.resolve_tag("refs/tags/v2.07", "v2.07", "V1.94") == "v2.07"
    with pytest.raises(ValueError, match="Invalid product version"):
        module.resolve_tag("refs/heads/codex/menu-ota-v101", "codex/menu-ota-v101", "bad")
    with pytest.raises(ValueError, match="Invalid release tag"):
        module.resolve_tag("refs/tags/vbad", "vbad", "V1.94")


def test_explicit_release_commit_creates_and_uploads_a_stable_release():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "build-release.yml"
    ).read_text(encoding="utf-8")
    assert "contains(github.event.head_commit.message, '[publish-release]')" in workflow
    assert "outputs:\n      tag_name: ${{ steps.resolve_tag.outputs.tag_name }}" in workflow
    assert "tag_name: ${{ needs.release.outputs.tag_name }}" in workflow
    assert "needs.release.outputs.tag_name != ''" in workflow
    assert "needs.release.outputs.tag_name == ''" in workflow


def test_version_tag_build_uses_default_branch_for_ota_baseline():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "build-release.yml"
    ).read_text(encoding="utf-8")
    assert (
        "OTA_BASELINE_BRANCH: \u0024{{ startsWith(github.ref, 'refs/tags/v') "
        "&& 'codex/menu-ota-v101' || github.head_ref || github.ref_name }}"
    ) in workflow


def test_previous_run_artifact_prefers_dedicated_baseline_and_skips_expired():
    downloader = _load_previous_release_downloader()
    artifacts = [
        {"id": 1, "name": "fault-assistant-linux-x64-build-7", "expired": False},
        {"id": 2, "name": "bpq-ota-baseline-linux-x64-build-7", "expired": False},
        {"id": 3, "name": "bpq-ota-baseline-linux-x64-build-6", "expired": False},
        {"id": 4, "name": "bpq-ota-baseline-linux-x64-build-7", "expired": True},
    ]
    selected = downloader.select_run_artifact(artifacts, "linux-x64", 7)
    assert selected["id"] == 2
    assert downloader.select_run_artifact(
        [{"id": 5, "name": "bpq-ota-baseline-linux-x64-build-7", "expired": True}],
        "linux-x64", 7
    ) is None


def test_previous_run_artifact_uses_full_installer_when_dedicated_baseline_is_absent():
    downloader = _load_previous_release_downloader()
    artifacts = [
        {"id": 11, "name": "fault-assistant-linux-x64-build-13", "expired": False},
        {"id": 12, "name": "fault-assistant-ota-linux-x64-build-13", "expired": False},
        {"id": 13, "name": "fault-assistant-ota-full-linux-x64-build-13", "expired": False},
    ]
    selected = downloader.select_run_artifact(artifacts, "linux-x64", 13)
    assert selected["id"] == 11


def test_download_artifact_member_extracts_only_root_full_installer(tmp_path, monkeypatch):
    import io

    downloader = _load_previous_release_downloader()
    memory = io.BytesIO()
    with zipfile.ZipFile(memory, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("fault-assistant-linux-x64.tar.gz", b"current-installer")
        archive.writestr("test-baseline/fault-assistant-linux-x64.tar.gz", b"old-build-123-installer")

    class Response(io.BytesIO):
        pass

    class FakeOpener:
        def open(self, request, timeout=0):
            return Response(memory.getvalue())

    monkeypatch.setattr(downloader, "_artifact_opener", lambda: FakeOpener())
    destination = tmp_path / "base.tar.gz"
    downloader.download_artifact_member(
        "https://api.github.com/repos/example/repo",
        {"id": 55, "name": "fault-assistant-linux-x64-build-7"},
        "token", "fault-assistant-linux-x64.tar.gz", destination
    )
    assert destination.read_bytes() == b"current-installer"



def _load_previous_release_downloader_extra():
    path = Path(__file__).resolve().parents[1] / "packaging" / "download_previous_release.py"
    spec = importlib.util.spec_from_file_location("bpq_download_previous_release_redirect", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_artifact_redirect_strips_authorization_only_on_cross_host_redirect():
    downloader = _load_previous_release_downloader_extra()
    handler = downloader.StripCrossHostAuthorizationRedirect()
    request = downloader.urllib.request.Request(
        "https://api.github.com/repos/example/repo/actions/artifacts/1/zip",
        headers={"Authorization": "Bearer top-secret", "User-Agent": "bpq-test"},
    )
    redirected = handler.redirect_request(
        request, None, 302, "Found", {},
        "https://artifact-storage.example.net/signed.zip?sig=abc",
    )
    assert redirected is not None
    assert "Authorization" not in redirected.headers
    assert "Authorization" not in redirected.unredirected_hdrs
    assert redirected.headers.get("User-agent") == "bpq-test"


def test_artifact_same_host_redirect_can_keep_authorization():
    downloader = _load_previous_release_downloader_extra()
    handler = downloader.StripCrossHostAuthorizationRedirect()
    request = downloader.urllib.request.Request(
        "https://api.github.com/repos/example/repo/actions/artifacts/1/zip",
        headers={"Authorization": "Bearer token"},
    )
    redirected = handler.redirect_request(
        request, None, 302, "Found", {},
        "https://api.github.com/storage/signed.zip",
    )
    assert redirected is not None
    assert redirected.headers.get("Authorization") == "Bearer token"


@pytest.mark.skipif(os.name == "nt", reason="Linux bundle symlinks are not used on Windows.")
def test_linux_symlinked_library_is_shipped_as_regular_ota_payload(tmp_path, monkeypatch):
    current = tmp_path / "current"
    base = tmp_path / "base"
    dist = tmp_path / "dist"
    (dist / "release").mkdir(parents=True)
    _write_bundle(base, "linux-x64", "base-lib", {"libfixture.so": b"old-library"})
    _write_bundle(current, "linux-x64", "new-lib", {})
    target = tmp_path / "libfixture-new.so"
    target.write_bytes(b"new-library")
    link = current / "_internal" / "libfixture.so"
    link.symlink_to(target)

    baseline = tmp_path / "baseline.tar.gz"
    _archive_bundle(base, baseline, "linux-x64")
    (tmp_path / "ota_apply.sh").write_text("helper", encoding="utf-8")

    monkeypatch.setattr(make_ota, "ROOT", tmp_path)
    monkeypatch.setattr(make_ota, "BUNDLE", current)
    monkeypatch.setattr(make_ota, "DIST", dist)
    output = make_ota.build("linux-x64", baseline)

    with tarfile.open(output, "r:gz") as archive:
        manifest = json.load(archive.extractfile("manifest.json"))
        member = archive.getmember("payload/_internal/libfixture.so")
        assert member.isfile(), "OTA payload must contain library bytes, not a symlink"
        assert archive.extractfile(member).read() == b"new-library"

    assert manifest["full_update"] is False
    assert "_internal/libfixture.so" in manifest["files"]
    assert "_internal/libfixture.so" not in manifest["deletes"]


@pytest.mark.parametrize("platform_name", ["windows-x64", "linux-x64"])
def test_builder_can_force_standalone_full_ota_even_with_a_valid_baseline(tmp_path, monkeypatch, platform_name):
    current = tmp_path / "current"
    base = tmp_path / "base"
    dist = tmp_path / "dist"
    (dist / "release").mkdir(parents=True)
    _write_bundle(base, platform_name, "base123", {
        "app/unchanged.py": b"same",
        "app/changed.py": b"old",
    })
    _write_bundle(current, platform_name, "new1234", {
        "app/unchanged.py": b"same",
        "app/changed.py": b"new",
        "app/added.py": b"added",
    })
    baseline = tmp_path / ("baseline.zip" if platform_name == "windows-x64" else "baseline.tar.gz")
    _archive_bundle(base, baseline, platform_name)
    helper_name = "ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh"
    (tmp_path / helper_name).write_text("helper", encoding="utf-8")

    monkeypatch.setattr(make_ota, "ROOT", tmp_path)
    monkeypatch.setattr(make_ota, "BUNDLE", current)
    monkeypatch.setattr(make_ota, "DIST", dist)
    monkeypatch.setenv("OTA_EXPECTED_BASE_COMMIT", "intentionally-not-the-baseline")
    output_name = "full-fallback.zip" if platform_name == "windows-x64" else "full-fallback.tar.gz"
    output = make_ota.build(platform_name, baseline, output_name, force_full=True)

    if platform_name == "windows-x64":
        with zipfile.ZipFile(output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            payload_names = {n[len("payload/"):] for n in archive.namelist() if n.startswith("payload/")}
    else:
        with tarfile.open(output, "r:gz") as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            payload_names = {n[len("payload/"):] for n in archive.getnames() if n.startswith("payload/")}

    expected_runtime = set(make_ota.runtime_files(current, platform_name))
    assert manifest["full_update"] is True
    assert manifest["base_commit"] == ""
    assert manifest["base_build"] == ""
    assert set(manifest["files"]) == payload_names == expected_runtime
    assert manifest["deletes"] == []
