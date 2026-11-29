"""Shared objects of the running program (settings, knowledge base, stores ...). Imported by every route module."""
from __future__ import annotations

import json
import logging
from pathlib import Path


from .config import FROZEN, Settings, bundled_data_dir
from . import llmcfg
from .accounts import Accounts
from .audit import Audit, Events, Snapshots, Usage
from .equipment import Equipment
from .notify import Notifier
from .drawings import Drawings
from .expert import Expert
from .flows import Flows
from .extract import (
    Candidates,
)
from .kb import KnowledgeBase
from .llm import LLM
from . import autobackup as autobackup_mod
from . import version
from .plans import Plans
from .store import LocalStore
from .public_cases import seed_public_cases
from .diagnosis_sessions import DiagnosisSessions



logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


log = logging.getLogger("app")


settings = Settings()


log.info("admin features: %s", "enabled" if settings.tokens else f"DISABLED (ADMIN_TOKEN empty) {settings.admin_hint()}")


kb = KnowledgeBase(settings.data_dir, fallback_dir=bundled_data_dir() if FROZEN else None)


llmcfg.apply(settings, llmcfg.load(settings))  # options saved from the admin page win over .env


llm = LLM(settings)


expert = Expert(settings.data_dir, Path(settings.local_dir) / "expert.json")


plans = Plans(settings.data_dir, Path(settings.local_dir) / "plans.json")


flows = Flows(settings.data_dir, Path(settings.local_dir) / "flows.json")


store = LocalStore(settings.local_dir)
seed_public_cases(store, settings.data_dir, bundled_data_dir() if FROZEN else None)

diagnoses = DiagnosisSessions(settings.local_dir)


candidates = Candidates(settings.local_dir)


audit = Audit(settings.local_dir)


usage = Usage(settings.local_dir)


events = Events(settings.local_dir)


equip = Equipment(settings.local_dir)


drawings = Drawings(settings.local_dir)


autobackup = autobackup_mod.AutoBackup(store, version.info()["version"])


notifier = Notifier(settings.local_dir, settings.notify_hosts)


accounts = Accounts(settings.local_dir)


snaps = Snapshots(settings.local_dir)


kb.set_local(store.entry_objects())


_SERIES_META = Path(settings.local_dir) / "series_meta.json"


def _load_series_meta() -> dict:
    try:
        d = json.loads(_SERIES_META.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


kb.set_categories(_load_series_meta())
