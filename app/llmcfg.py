"""LLM options saved from the admin page (local/llm.json); they override the .env values and take effect at once.

Nothing saved = the .env settings stay in charge. Provider "none" = template-only mode (no model is called).
The file holds API keys, so it is never included in the backup zip.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .config import Settings

FILE = "llm.json"
PROVIDERS = ("none", "anthropic", "openai", "ollama")
PROFILES = ("auto", "small", "full")


def path(settings: Settings) -> Path:
    return Path(settings.local_dir) / FILE


def load(settings: Settings) -> dict:
    try:
        data = json.loads(path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(settings: Settings, cfg: dict) -> None:
    p = path(settings)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)


def apply(settings: Settings, cfg: dict) -> None:
    """Copy the saved options onto the live settings (the LLM client reads them on refresh())."""
    settings.load_llm_env()  # start from .env so that clearing a saved key falls back to it
    if not cfg:
        return
    provider = cfg.get("provider")
    if provider in PROVIDERS:
        settings.provider = provider
    keys, bases = cfg.get("keys") or {}, cfg.get("bases") or {}
    if keys.get("anthropic"):
        settings.anthropic_key = str(keys["anthropic"])
    if keys.get("openai"):
        settings.openai_key = str(keys["openai"])
    if bases.get("anthropic"):
        settings.anthropic_base = str(bases["anthropic"]).rstrip("/")
    if bases.get("openai"):
        settings.openai_base = str(bases["openai"]).rstrip("/")
    if bases.get("ollama"):
        settings.ollama_base = str(bases["ollama"]).rstrip("/")
    settings.model = str(cfg.get("model") or "")
    if "vision" in cfg:
        settings.vision = bool(cfg["vision"])
    prof = cfg.get("profile", "auto")
    settings.small_model = (settings.provider == "ollama") if prof in ("", "auto", None) else prof == "small"


def view(settings: Settings, enabled: bool, model: str) -> dict:
    """What the admin page shows (never the key itself)."""
    cfg = load(settings)
    p = settings.provider
    key = {"anthropic": settings.anthropic_key, "openai": settings.openai_key}.get(p, "")
    base = {"anthropic": settings.anthropic_base, "openai": settings.openai_base, "ollama": settings.ollama_base}.get(p, "")
    return {
        "provider": p,
        "model": settings.model,
        "default_model": settings.default_model(),
        "base_url": base,
        "has_key": bool(key),
        "key_hint": ("…" + key[-4:]) if len(key) >= 8 else ("已设置" if key else ""),
        "needs_key": p in ("anthropic", "openai"),
        "vision": settings.vision,
        "profile": cfg.get("profile", "auto"),
        "enabled": enabled,
        "saved": bool(cfg),
        "effective_model": model,
        "mode": "template+llm" if enabled else "template",
    }
