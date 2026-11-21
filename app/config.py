"""Runtime configuration, read from environment variables (.env via docker compose)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))  # running as a PyInstaller binary
# Folder holding the binary (user-editable data/.env live here); otherwise the cwd.
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path.cwd()
# Folder with files bundled inside the binary.
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def load_dotenv() -> None:
    """Minimal .env loader for the standalone binary (Docker passes env vars itself)."""
    # ".env.txt" / "env.txt": what Windows gives you when file extensions are hidden
    names = (".env", ".env.txt", "env.txt")
    for path in [APP_DIR / n for n in names] + [Path.cwd() / ".env"]:
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key.strip(), value)


def bundled_data_dir() -> Path:
    """The data folder shipped inside the program (used for files missing from an older external data folder)."""
    return BUNDLE_DIR / "data"


def data_file(data_dir: str | Path, rel: str) -> Path:
    """data_dir/rel, or the copy bundled in the program when the external data folder lacks it."""
    p = Path(data_dir) / rel
    return p if p.is_file() else bundled_data_dir() / rel


def _default_data_dir() -> str:
    if os.getenv("DATA_DIR"):
        return os.environ["DATA_DIR"]
    if FROZEN:
        external = APP_DIR / "data"
        return str(external if external.is_dir() else BUNDLE_DIR / "data")
    return "data"


def _default_local_dir() -> str:
    if os.getenv("LOCAL_DIR"):
        return os.environ["LOCAL_DIR"]
    return str(APP_DIR / "local") if FROZEN else "local"


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _provider() -> str:
    p = os.getenv("LLM_PROVIDER", "").strip().lower()
    if p:
        return p
    if os.getenv("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.getenv("OPENAI_API_KEY"):
        return "openai"
    return "none"


class Settings:
    def __init__(self) -> None:
        if FROZEN:
            load_dotenv()
        self.data_dir = _default_data_dir()
        self.local_dir = _default_local_dir()  # writable: admin-entered knowledge
        raw_token = os.getenv("ADMIN_TOKEN", "").strip()
        if len(raw_token) >= 2 and raw_token[0] == raw_token[-1] and raw_token[0] in "\"'":
            raw_token = raw_token[1:-1].strip()  # docker env_file keeps quotes literally; drop them
        self.admin_token = raw_token  # empty = admin features disabled
        # who may log in: ADMIN_TOKEN (name "管理员"), ADMIN_TOKENS="张三:令牌1,李四:令牌2" (named admins, so the
        # audit log shows who did what) and VIEW_TOKEN / VIEW_TOKENS (read-only: look, but change nothing)
        self._extra_tokens: list[tuple[str, str, str]] = []  # (name, token, role)
        for var, role in (("ADMIN_TOKENS", "admin"), ("VIEW_TOKEN", "viewer"), ("VIEW_TOKENS", "viewer")):
            for part in os.getenv(var, "").split(","):
                part = part.strip().strip("\"'")
                if not part:
                    continue
                name, sep, tok = part.partition(":")
                if not sep:
                    name, tok = ("查看者" if role == "viewer" else "管理员"), part
                name, tok = name.strip()[:20] or "未命名", tok.strip()
                if tok:
                    self._extra_tokens.append((name, tok, role))
        self.site_title = os.getenv("SITE_TITLE", "").strip()[:40]  # default page title; the admin page can override it
        self.max_upload_mb = float(os.getenv("MAX_UPLOAD_MB", "60"))
        # after a manual (PDF) is uploaded/scanned, look for its fault table automatically; results wait for review
        self.auto_extract = _bool("AUTO_EXTRACT", True)
        self.auto_ocr = _bool("AUTO_OCR", True)  # scanned PDFs are read with OCR on upload when an engine is installed
        self.ocr_max_pages = max(1, int(os.environ.get("OCR_MAX_PAGES", "800") or 800))  # scanned pages read per document
        self.auto_accept_extract = _bool("AUTO_ACCEPT_EXTRACT", False)  # True: enable extracted entries without review
        self.max_import_mb = float(os.getenv("MAX_IMPORT_MB", "200"))  # official manuals are big
        self.load_llm_env()

        self.max_image_mb = float(os.getenv("MAX_IMAGE_MB", "10"))
        self.case_review = _bool("CASE_REVIEW", True)  # new cases wait for the admin's approval before anyone sees them
        self.notify_hosts = os.getenv("NOTIFY_WEBHOOK_HOSTS", "")  # extra allowed robot hosts (default: qyapi.weixin.qq.com only)
        self.cases_enabled = _bool("CASES_ENABLED", True)  # anyone on the query page may record a repair result
        self.rate_limit_per_min = int(os.getenv("RATE_LIMIT_PER_MIN", "20"))
        self.trust_proxy = _bool("TRUST_PROXY", False)

    def load_llm_env(self) -> None:
        """(Re)read the LLM options from the environment; the admin page's saved options are applied on top."""
        self.provider = _provider()  # none | anthropic | openai | ollama
        self.model = os.getenv("LLM_MODEL", "")
        self.vision = _bool("LLM_VISION", True)
        # small = short prompt + fixed answer format for weak local models; full = for strong models
        prof = os.getenv("LLM_PROFILE", "auto").strip().lower()
        self.small_model = (self.provider == "ollama") if prof in ("", "auto") else prof == "small"
        self.timeout = float(os.getenv("LLM_TIMEOUT", "120"))
        self.max_tokens = int(os.getenv("LLM_MAX_TOKENS", "1200"))

        self.anthropic_key = os.getenv("ANTHROPIC_API_KEY", "")
        self.anthropic_base = os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
        self.openai_key = os.getenv("OPENAI_API_KEY", "")
        self.openai_base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.ollama_base = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434").rstrip("/")

    @property
    def tokens(self) -> list[tuple[str, str, str]]:
        """Everyone who may log in: (name, token, role)."""
        base = [("管理员", self.admin_token, "admin")] if self.admin_token else []
        return base + self._extra_tokens

    def admin_hint(self) -> dict:
        """Why admin is off, for the login page (shown only when ADMIN_TOKEN is empty)."""
        files = []
        for path in dict.fromkeys([APP_DIR / ".env", Path.cwd() / ".env"]):
            has_key = False
            if path.is_file():
                try:
                    has_key = any(
                        ln.strip().startswith("ADMIN_TOKEN") and ln.partition("=")[2].strip().strip("\"'") != ""
                        for ln in path.read_text(encoding="utf-8-sig").splitlines()
                    )
                except OSError:
                    pass
            files.append({"path": str(path), "exists": path.is_file(), "has_token": has_key})
        example = APP_DIR / ".env.example"
        example_token = False
        if example.is_file():
            try:
                example_token = any(
                    ln.strip().startswith("ADMIN_TOKEN") and ln.partition("=")[2].strip().strip("\"'") != ""
                    for ln in example.read_text(encoding="utf-8-sig").splitlines()
                )
            except OSError:
                pass
        return {
            "example_has_token": example_token and not any(f["exists"] for f in files),
            "frozen": FROZEN,
            "in_docker": Path("/.dockerenv").exists(),
            "variable_present": "ADMIN_TOKEN" in os.environ,
            "env_files": files,
        }

    def default_model(self) -> str:
        if self.model:
            return self.model
        return {
            "anthropic": "claude-sonnet-5-5",
            "openai": "gpt-4o",
            "ollama": "qwen2.5vl:7b",
        }.get(self.provider, "")
