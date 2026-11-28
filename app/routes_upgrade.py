"""Local OTA upgrades for Windows/Linux standalone distributions."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from fastapi import BackgroundTasks, File, HTTPException, Request, UploadFile
from pydantic import BaseModel

from .config import APP_DIR, FROZEN
from .deps import settings
from .core import admin, _note
from . import version

MAX_OTA_BYTES = 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_UNPACKED_BYTES = 2 * 1024 * 1024 * 1024
UPDATE_LOCK = threading.Lock()


class OTAValidationError(ValueError):
    """An OTA package failed platform, compatibility, layout, or checksum validation."""


def runtime_platform() -> str | None:
    machine = platform.machine().lower()
    if machine not in ("x86_64", "amd64", "x64"):
        return None
    if sys.platform == "win32":
        return "windows-x64"
    if sys.platform.startswith("linux"):
        return "linux-x64"
    return None


def _version_tuple(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"[vV]?(\d+)\.(\d{1,3})", str(value or "").strip())
    if not match:
        raise OTAValidationError(f"版本号格式不正确：{value!r}")
    return int(match.group(1)), int(match.group(2))


def _member_name(name: str) -> bool:
    """Validate a POSIX archive member path without allowing traversal or Windows separators."""
    path = PurePosixPath(name)
    return (
        bool(name)
        and "\\" not in name
        and not path.is_absolute()
        and path.as_posix() == name
        and all(part not in ("", ".", "..") for part in path.parts)
    )


def _runtime_member(name: str, platform_name: str) -> bool:
    executable = "fault-assistant.exe" if platform_name == "windows-x64" else "fault-assistant"
    return _member_name(name) and (name == executable or name.startswith("_internal/"))


def _archive_index(path: Path, platform_name: str):
    expected_ext = ".zip" if platform_name == "windows-x64" else ".tar.gz"
    if not path.name.lower().endswith(expected_ext):
        raise OTAValidationError(f"{platform_name} 升级包必须使用 {expected_ext} 格式")
    if platform_name == "windows-x64":
        try:
            archive = zipfile.ZipFile(path, "r")
        except (OSError, zipfile.BadZipFile) as exc:
            raise OTAValidationError("升级包不是有效的 ZIP 文件") from exc
        infos = archive.infolist()
        names = [item.filename for item in infos]
        if len(names) != len(set(names)):
            archive.close()
            raise OTAValidationError("升级包包含重复文件名")
        for item in infos:
            mode = (item.external_attr >> 16) & 0o170000
            if item.is_dir() or mode == 0o120000 or not _member_name(item.filename):
                archive.close()
                raise OTAValidationError("升级包包含目录、链接或不安全路径")
        return "zip", archive, {item.filename: item for item in infos}
    try:
        archive = tarfile.open(path, "r:gz")
    except (OSError, tarfile.TarError) as exc:
        raise OTAValidationError("升级包不是有效的 TAR.GZ 文件") from exc
    members = archive.getmembers()
    names = [item.name for item in members]
    if len(names) != len(set(names)):
        archive.close()
        raise OTAValidationError("升级包包含重复文件名")
    for item in members:
        if not item.isfile() or not _member_name(item.name):
            archive.close()
            raise OTAValidationError("升级包只能包含普通文件，且不能包含不安全路径")
    return "tar", archive, {item.name: item for item in members}


def _validate_checksum_list(raw: bytes, files: dict) -> None:
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise OTAValidationError("files.sha256 编码无效") from exc
    expected = [f"{files[name]['sha256']}  payload/{name}" for name in sorted(files)]
    if lines != expected:
        raise OTAValidationError("files.sha256 与 manifest 文件清单不一致")


def validate_ota_archive(path: Path, platform_name: str, current_version: str, current_commit: str = "") -> dict:
    """Validate a v2 file-level OTA package, including exact baseline and payload checksums."""
    if platform_name not in ("windows-x64", "linux-x64"):
        raise OTAValidationError("当前系统不支持 OTA 升级")
    kind, archive, index = _archive_index(Path(path), platform_name)
    try:
        helper = "ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh"
        required = {"manifest.json", "files.sha256", "delete.list", helper}
        if not required.issubset(index):
            if platform_name == "windows-x64" and ("fault-assistant.exe" in index or any(name.startswith("_internal/") for name in index)):
                raise OTAValidationError("你上传的是完整安装包，不是 OTA 升级包。请使用文件名含 ota-full 的完整 OTA 包。")
            raise OTAValidationError("升级包缺少 manifest、校验清单或平台升级脚本；如果从 GitHub 下载了 Actions Artifact，请上传其内部的 OTA 文件，而不是外层 ZIP 容器。")
        raw = _read_member(kind, archive, "manifest.json", MAX_MANIFEST_BYTES)
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise OTAValidationError("manifest.json 格式无效") from exc
        if not isinstance(manifest, dict) or manifest.get("format") != "bpq-ota-v2" or manifest.get("app_id") != "bpq":
            raise OTAValidationError("升级包类型不匹配或版本清单缺失")
        if manifest.get("platform") != platform_name:
            raise OTAValidationError(f"升级包平台不匹配：需要 {platform_name}，实际为 {manifest.get('platform')}")
        if not isinstance(manifest.get("version"), str) or not manifest.get("version"):
            raise OTAValidationError("升级包没有版本号")
        target = _version_tuple(manifest["version"])
        installed = _version_tuple(current_version)
        minimum = _version_tuple(manifest.get("min_version", ""))
        if target < installed:
            raise OTAValidationError(f"不允许降级：当前 {current_version}，升级包为 {manifest['version']}")
        if installed < minimum:
            raise OTAValidationError(f"当前版本 {current_version} 低于此升级包要求的最低版本 {manifest.get('min_version')}")
        full_update = manifest.get("full_update")
        if not isinstance(full_update, bool):
            raise OTAValidationError("full_update 标记无效")
        if not full_update:
            base_commit = str(manifest.get("base_commit") or "")
            if not base_commit:
                raise OTAValidationError("增量包没有基准提交号")
            if not current_commit or current_commit != base_commit:
                raise OTAValidationError(
                    f"当前程序提交号与增量包基准不一致（当前 {current_commit or '未知'}，需要 {base_commit}）；请改用目标版本相同、文件名含 ota-full 的完整 OTA 包，无需逐版升级"
                )
        files = manifest.get("files")
        if not isinstance(files, dict):
            raise OTAValidationError("升级包文件清单无效")
        deletes = manifest.get("deletes")
        if not isinstance(deletes, list):
            raise OTAValidationError("升级包删除清单无效")
        delete_set = set()
        for name in deletes:
            if not isinstance(name, str) or not _runtime_member(name, platform_name):
                raise OTAValidationError(f"删除清单包含不安全路径：{name!r}")
            if name in delete_set:
                raise OTAValidationError(f"删除清单包含重复路径：{name}")
            delete_set.add(name)
        total = 0
        for name, metadata in files.items():
            if not _runtime_member(name, platform_name):
                raise OTAValidationError(f"文件清单包含不安全路径：{name!r}")
            if name in delete_set:
                raise OTAValidationError(f"同一文件不能同时更新和删除：{name}")
            if not isinstance(metadata, dict):
                raise OTAValidationError(f"{name} 的校验信息无效")
            declared_size, declared_hash = metadata.get("size"), metadata.get("sha256")
            if isinstance(declared_size, bool) or not isinstance(declared_size, int) or declared_size < 0:
                raise OTAValidationError(f"{name} 的文件大小无效")
            if not re.fullmatch(r"[0-9a-f]{64}", str(declared_hash or "")):
                raise OTAValidationError(f"{name} 的 SHA256 格式无效")
            archive_name = "payload/" + name
            if archive_name not in index:
                raise OTAValidationError(f"升级包缺少文件：{name}")
            size, digest = _hash_member(kind, archive, archive_name, MAX_UNPACKED_BYTES)
            total += size
            if total > MAX_UNPACKED_BYTES or size != declared_size or digest != declared_hash:
                raise OTAValidationError(f"{name} 完整性校验失败（文件大小或 SHA256 不一致）")
        if full_update and not files:
            raise OTAValidationError("完整升级包不包含程序文件")
        expected_names = required | {"payload/" + name for name in files}
        if set(index) != expected_names:
            raise OTAValidationError("升级包包含未声明文件或缺失文件")
        _validate_checksum_list(_read_member(kind, archive, "files.sha256", MAX_MANIFEST_BYTES), files)
        delete_raw = _read_member(kind, archive, "delete.list", MAX_MANIFEST_BYTES)
        expected_delete_raw = "".join(name + "\n" for name in sorted(deletes)).encode("utf-8")
        if delete_raw != expected_delete_raw:
            raise OTAValidationError("delete.list 与 manifest 删除清单不一致")
        helper_size, helper_hash = _hash_member(kind, archive, helper, 10 * 1024 * 1024)
        if helper_size < 1 or helper_hash != manifest.get("helper_sha256"):
            raise OTAValidationError("升级辅助脚本 SHA256 校验失败")
        return manifest
    finally:
        archive.close()


def _open_member(kind: str, archive, name: str) -> BinaryIO:
    stream = archive.open(name, "r") if kind == "zip" else archive.extractfile(name)
    if stream is None:
        raise OTAValidationError(f"升级包缺少文件：{name}")
    return stream


def _read_member(kind: str, archive, name: str, limit: int) -> bytes:
    with _open_member(kind, archive, name) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise OTAValidationError(f"升级包中的 {name} 文件过大")
    return data


def _hash_member(kind: str, archive, name: str, limit: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with _open_member(kind, archive, name) as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise OTAValidationError(f"升级包中的 {name} 文件超过大小限制")
            digest.update(chunk)
    return size, digest.hexdigest()


def _updates_root() -> Path:
    path = Path(settings.local_dir) / "_updates"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _package_dir(package_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", package_id or ""):
        raise HTTPException(400, "升级包编号无效")
    return _updates_root() / package_id


def _unwrap_github_artifact_ota(source: Path, destination: Path, platform_name: str) -> bool:
    """Extract the actual OTA file from a one-file GitHub Actions Artifact ZIP container.

    GitHub downloads every Actions Artifact as a ZIP, even when the artifact contains a
    .tar.gz file. A Windows OTA is itself a ZIP, so the downloaded Artifact is a ZIP
    containing another ZIP. Only explicitly named BPQ OTA files are accepted here.
    """
    try:
        artifact = zipfile.ZipFile(source, "r")
    except (OSError, zipfile.BadZipFile):
        return False

    expected_suffix = ".zip" if platform_name == "windows-x64" else ".tar.gz"
    expected_names = {
        f"fault-assistant-ota-{platform_name}{expected_suffix}",
        f"fault-assistant-ota-full-{platform_name}{expected_suffix}",
    }
    installer_name = (
        f"fault-assistant-{platform_name}.zip"
        if platform_name == "windows-x64"
        else f"fault-assistant-{platform_name}.tar.gz"
    )
    temp_path = destination.with_name(destination.name + ".unwrapped")
    try:
        with artifact:
            infos = artifact.infolist()
            names = {item.filename for item in infos}
            # A real Windows OTA already has its manifest at the archive root.
            if "manifest.json" in names:
                return False

            files = [item for item in infos if not item.is_dir()]
            if len(files) != 1:
                return False

            item = files[0]
            mode = (item.external_attr >> 16) & 0o170000
            if not _member_name(item.filename) or mode == 0o120000:
                raise OTAValidationError("GitHub Artifact 容器中的文件路径不安全，已拒绝提取。")

            inner_name = PurePosixPath(item.filename).name
            if inner_name == installer_name:
                raise OTAValidationError(
                    "你选择的是完整安装包，不是 OTA 升级包。请下载名称含 "
                    f"ota-full 的 OTA Artifact（当前平台：{platform_name}）。"
                )
            if inner_name not in expected_names:
                return False
            if item.file_size < 1 or item.file_size > MAX_OTA_BYTES:
                raise OTAValidationError("GitHub Artifact 内部 OTA 文件大小无效或超过 1 GB。")

            written = 0
            with artifact.open(item, "r") as incoming, temp_path.open("wb") as outgoing:
                while chunk := incoming.read(1024 * 1024):
                    written += len(chunk)
                    if written > MAX_OTA_BYTES:
                        raise OTAValidationError("GitHub Artifact 内部 OTA 文件超过 1 GB 限制。")
                    outgoing.write(chunk)
            if written != item.file_size:
                raise OTAValidationError("GitHub Artifact 内部 OTA 文件读取不完整。")
        os.replace(temp_path, destination)
        return True
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


async def _save_upload(upload: UploadFile, destination: Path) -> None:
    size = 0
    with destination.open("wb") as target:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_OTA_BYTES:
                raise HTTPException(413, "OTA 升级包超过 1 GB 限制")
            target.write(chunk)
        target.flush()
        os.fsync(target.fileno())
    if size < 1:
        raise HTTPException(400, "升级包为空")


def _extract_helper(path: Path, platform_name: str, destination: Path) -> None:
    kind, archive, _ = _archive_index(path, platform_name)
    helper = "ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh"
    try:
        with _open_member(kind, archive, helper) as source, destination.open("wb") as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
    finally:
        archive.close()
    if platform_name == "linux-x64":
        destination.chmod(0o700)


def _append_ota_log(path: Path, message: str) -> bool:
    """Append and fsync one log line; report permission/disk errors to the caller."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
            stream.flush()
            os.fsync(stream.fileno())
        return True
    except OSError:
        return False


def _powershell_preflight(helper: Path, powershell_exe: str, log_path: Path) -> bool:
    """Parse the complete updater script before the running application is stopped."""
    def ps_quote(value: str) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    parse_script = (
        "$tokens=$null; $parseErrors=$null; "
        "[System.Management.Automation.Language.Parser]::ParseFile("
        + ps_quote(str(helper.resolve()))
        + ", [ref]$tokens, [ref]$parseErrors) | Out-Null; "
        "if ($parseErrors.Count -gt 0) { "
        "foreach ($item in $parseErrors) { [Console]::Error.WriteLine($item.ToString()) }; "
        "exit 1 }; "
        "Write-Output 'BPQ_OTA_PARSE_OK'"
    )
    encoded = base64.b64encode(parse_script.encode("utf-16le")).decode("ascii")
    command = [
        powershell_exe, "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded,
    ]
    try:
        result = subprocess.run(
            command, cwd=str(helper.parent), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, check=False,
        )
    except Exception as exc:
        _append_ota_log(log_path, f"PowerShell syntax preflight could not run: {type(exc).__name__}: {exc}")
        return False
    if result.returncode != 0 or "BPQ_OTA_PARSE_OK" not in (result.stdout or ""):
        details = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()[-6000:]
        _append_ota_log(
            log_path,
            f"PowerShell syntax preflight FAILED; exit_code={result.returncode}; "
            f"old application was NOT stopped. Details:\\n{details or '(no parser output)'}",
        )
        return False
    _append_ota_log(log_path, "PowerShell syntax preflight passed.")
    return True


def _launch_helper(helper: Path, archive: Path, install_dir: Path, platform_name: str, port: int, manifest: dict) -> None:
    """Start the detached updater, log the launch synchronously, then stop this server process."""
    log_path = install_dir / ".ota-update.log"
    pid = os.getpid()
    _append_ota_log(log_path, f"OTA launcher entered; platform={platform_name}; parent_pid={pid}; package={archive}")
    try:
        time.sleep(0.6)
        if platform_name == "windows-x64":
            script_arguments = [
                "-Package", str(archive), "-InstallDir", str(install_dir),
                "-OldProcessId", str(pid), "-Port", str(port), "-Version", str(manifest["version"]),
            ]
            def ps_quote(value: str) -> str:
                return "'" + str(value).replace("'", "''") + "'"
            ps_script = "& " + ps_quote(helper) + " " + " ".join(
                arg if arg.startswith("-") else ps_quote(arg) for arg in script_arguments
            )
            encoded_command = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
            powershell_exe = shutil.which("pwsh.exe") or shutil.which("powershell.exe") or "powershell.exe"
            if not _powershell_preflight(helper, powershell_exe, log_path):
                UPDATE_LOCK.release()
                return
            command = [
                powershell_exe, "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded_command,
            ]
            # Avoid DETACHED_PROCESS: it can make Windows PowerShell exit before the script starts
            # under some hosted/job-object environments. Redirected output keeps the helper hidden.
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            console_log_path = install_dir / ".ota-helper-console.log"
            # Start each attempt with a fresh console log so an old handshake cannot be reused.
            console_log_path.write_text("", encoding="utf-8")
            with console_log_path.open("ab") as console_log:
                console_log.flush()
                process = subprocess.Popen(
                    command, cwd=str(install_dir), stdin=subprocess.DEVNULL,
                    stdout=console_log, stderr=console_log, creationflags=flags, close_fds=True,
                )
        else:
            command = [
                "/bin/bash", str(helper), str(archive), str(install_dir), str(pid), str(port),
                manifest["version"],
            ]
            with log_path.open("ab") as log:
                log.flush()
                process = subprocess.Popen(
                    command, cwd=str(install_dir), stdin=subprocess.DEVNULL,
                    stdout=log, stderr=log, start_new_session=True, close_fds=True,
                )
        _append_ota_log(log_path, f"Updater process launched; helper_pid={process.pid}; command={command!r}")
        if platform_name == "windows-x64":
            # Do not terminate the server until PowerShell proves it has entered the helper script.
            ready_marker = "BPQ_OTA_HELPER_READY"
            ready_deadline = time.monotonic() + 15.0
            helper_ready = False
            while time.monotonic() < ready_deadline:
                exit_code = process.poll()
                if exit_code is not None:
                    try:
                        console_output = console_log_path.read_text(encoding="utf-8", errors="replace")[-6000:]
                    except OSError:
                        console_output = "(无法读取 PowerShell 控制台日志)"
                    _append_ota_log(
                        log_path,
                        f"PowerShell exited before helper handshake; exit_code={exit_code}. "
                        f"Console output follows:\n{console_output or '(empty)'}\nServer left running.",
                    )
                    UPDATE_LOCK.release()
                    return
                try:
                    current_log = log_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    current_log = ""
                try:
                    console_output = console_log_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    console_output = ""
                if ready_marker in console_output:
                    helper_ready = True
                    break
                time.sleep(0.2)
            if not helper_ready:
                process.terminate()
                _append_ota_log(
                    log_path,
                    f"PowerShell helper did not send its startup handshake within 15 seconds. "
                    f"See {console_log_path.name}; server left running.",
                )
                UPDATE_LOCK.release()
                return
        else:
            time.sleep(1.0)
            exit_code = process.poll()
            if exit_code is not None:
                _append_ota_log(log_path, f"Updater exited before parent shutdown; exit_code={exit_code}. Server left running.")
                UPDATE_LOCK.release()
                return
        _append_ota_log(log_path, f"Updater handshake confirmed; stopping server process {pid}; updater {process.pid} will continue.")
        os.kill(pid, signal.SIGTERM)
    except Exception as exc:
        _append_ota_log(log_path, f"Updater launch failed: {type(exc).__name__}: {exc}")
        try:
            UPDATE_LOCK.release()
        except RuntimeError:
            pass


def _require_standalone() -> tuple[str, Path]:
    platform_name = runtime_platform()
    if not FROZEN or not platform_name:
        raise HTTPException(409, "本地 OTA 仅支持 Windows / Linux x64 独立版；源码运行不支持")
    install_dir = Path(sys.executable).resolve().parent
    if install_dir != APP_DIR.resolve():
        raise HTTPException(409, "无法确定独立程序安装目录，已取消升级")
    return platform_name, install_dir


@admin.get("/upgrade/status")
def admin_upgrade_status() -> dict:
    platform_name = runtime_platform()
    return {
        "supported": bool(FROZEN and platform_name),
        "platform": platform_name,
        "version": version.info()["version"],
        "version_label": version.label(),
        "commit": version.info().get("commit", ""),
        "build": version.info().get("build", ""),
        "date": version.info().get("date", ""),
    }


@admin.post("/upgrade/upload")
async def admin_upgrade_upload(file: UploadFile = File(...)) -> dict:
    platform_name, _ = _require_standalone()
    filename = (file.filename or "").lower()
    suffix = ".zip" if platform_name == "windows-x64" else ".tar.gz"
    linux_artifact_container = platform_name == "linux-x64" and filename.endswith(".zip")
    if not filename.endswith(suffix) and not linux_artifact_container:
        expected = ".zip（也可直接选择 GitHub 下载的 Artifact ZIP）" if platform_name == "windows-x64" else ".tar.gz（也可选择 GitHub 下载的 Artifact ZIP）"
        raise HTTPException(400, f"当前平台需要选择 {expected} OTA 升级包")
    package_id = uuid.uuid4().hex
    stage = _updates_root() / package_id
    stage.mkdir(parents=True, exist_ok=False)
    archive_path = stage / ("package" + suffix)
    helper_path = stage / ("ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh")
    try:
        if linux_artifact_container:
            container_path = stage / "artifact-container.zip"
            await _save_upload(file, container_path)
            if not _unwrap_github_artifact_ota(container_path, archive_path, platform_name):
                raise OTAValidationError("无法识别这个 GitHub Artifact ZIP。请确认内部包含 fault-assistant-ota-linux-x64.tar.gz 或 fault-assistant-ota-full-linux-x64.tar.gz。")
        else:
            await _save_upload(file, archive_path)
            if platform_name == "windows-x64":
                _unwrap_github_artifact_ota(archive_path, archive_path, platform_name)
        manifest = validate_ota_archive(archive_path, platform_name, version.info()["version"], version.info().get("commit", ""))
        _extract_helper(archive_path, platform_name, helper_path)
        (stage / "package.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "package_id": package_id, "manifest": manifest}
    except OTAValidationError as exc:
        shutil.rmtree(stage, ignore_errors=True)
        raise HTTPException(400, str(exc)) from exc
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    finally:
        await file.close()


class ApplyIn(BaseModel):
    package_id: str


@admin.post("/upgrade/apply", status_code=202)
def admin_upgrade_apply(body: ApplyIn, background_tasks: BackgroundTasks, request: Request) -> dict:
    platform_name, install_dir = _require_standalone()
    if not UPDATE_LOCK.acquire(blocking=False):
        raise HTTPException(409, "升级任务已经启动，请勿重复提交")
    try:
        stage = _package_dir(body.package_id)
        suffix = ".zip" if platform_name == "windows-x64" else ".tar.gz"
        archive = stage / ("package" + suffix)
        helper = stage / ("ota_apply.ps1" if platform_name == "windows-x64" else "ota_apply.sh")
        if not archive.is_file() or not helper.is_file():
            raise HTTPException(404, "找不到已校验的升级包，请重新上传")
        manifest = validate_ota_archive(archive, platform_name, version.info()["version"], version.info().get("commit", ""))
        _extract_helper(archive, platform_name, helper)
        port = int(os.environ.get("PORT", "8080"))
        if not 1 <= port <= 65535:
            port = 8080
        _note(request, f"启动 OTA 升级：{manifest['version']}（{platform_name}）")
        log_path = install_dir / ".ota-update.log"
        log_written = _append_ota_log(
            log_path,
            f"Upgrade request accepted; platform={platform_name}; target_version={manifest['version']}; "
            f"base_commit={manifest.get('base_commit') or 'full-update'}; package={archive}",
        )
        if not log_written:
            raise HTTPException(500, f"无法写入升级日志：{log_path}；请检查安装目录的写入权限和磁盘空间。")
        background_tasks.add_task(_launch_helper, helper, archive, install_dir, platform_name, port, manifest)
        return {"ok": True, "message": "升级任务已启动，服务即将停止并自动重启。升级过程和回滚结果记录在安装目录的 .ota-update.log。"}
    except HTTPException:
        UPDATE_LOCK.release()
        raise
    except OTAValidationError as exc:
        UPDATE_LOCK.release()
        raise HTTPException(400, str(exc)) from exc
