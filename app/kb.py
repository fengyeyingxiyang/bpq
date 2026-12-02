"""Fault-code knowledge base: loads *.psv files and looks codes up."""
from __future__ import annotations

import difflib
import json
from collections import Counter
import logging
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path

log = logging.getLogger("kb")

# How the drive clears this fault (shown to the user, Chinese labels).
RESET_LABELS = {
    "power": "需排除原因后断电重启，不能自动复位",
    "auto": "排除原因后可复位，或开启自动重启功能",
    "rsf": "排除原因后需用复位输入/按键复位，不支持自动重启",
    "hrfc": "需开启扩展故障复位后才能复位",
    "self": "原因消除后自动清除",
    "": "",
}

# letters+digits (OCF, SCF1, F07801), dotted (E.OC1), dashed (F-001, Err-02) and plain numbers (2310, ABB/Danfoss)
_TOKEN_RE = re.compile(
    # Prefix + dot + alphanumeric suffix (for example Mitsubishi E.OC1 / A.05).
    r"(?<![A-Za-z0-9])[A-Za-z]\.[A-Za-z0-9]{2,5}(?![A-Za-z0-9])"
    # Prefix/alphanumeric family + dot + numeric subcode (for example MD520 E002.1).
    r"|(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]{1,5}\.\d{1,3}(?![A-Za-z0-9])"
    # Hyphenated or separated fault codes (for example F-001 / Err-02).
    r"|(?<![A-Za-z0-9])[A-Za-z]{1,4}[\-\s]\d{1,5}(?![A-Za-z0-9])"
    # Plain alphanumeric codes. Do not accept a truncated prefix before extra
    # letters, digits, or a dot (F078010 must not be read as F07801).
    r"|(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]{1,5}(?:\.[A-Za-z])?(?![A-Za-z0-9.])"
    # Standalone numeric codes only; numbers embedded in model names like ACS880
    # are not fault codes.
    r"|(?<![A-Za-z0-9.])\d{2,5}(?![A-Za-z0-9.])"
)


def norm(code: str) -> str:
    """Normalize a code while preserving numeric subcode separators such as E002.1."""
    value = re.sub(r"[\s_-]", "", code).lower()
    # In these formats the dot separates distinct fault identities (E002.1 != E0021).
    # Other legacy punctuation, such as Mitsubishi E.OC1, remains optional.
    if re.fullmatch(r"[a-z][a-z0-9]{0,5}\.\d{1,3}", value):
        return value
    return value.replace(".", "")


@dataclass
class Entry:
    series: str
    code: str
    name: str
    cause: str
    remedy: str
    reset: str
    source: str
    id: str = ""
    origin: str = "manual"  # manual = from data/*.psv, local = typed by the admin, auto = extracted from an uploaded manual, case = recorded on site after a repair
    brand: str = ""
    reporter: str = ""  # case entries: who recorded it
    hits: int = 0  # case entries: how many others confirmed it
    ts: int = 0  # case entries: when it was recorded

    def to_dict(self) -> dict:
        d = asdict(self)
        d["reset_label"] = RESET_LABELS.get(self.reset, "")
        return d


CATEGORIES = ["变频器", "PLC", "软启动器", "传感器/仪表", "HMI/触摸屏", "低压电器", "其他"]
DEFAULT_CATEGORY = "变频器"
_CAT_RX = [
    ("PLC", re.compile(r"plc|\bs7[- ]?\d|logix|\b17[56]\d|micro ?8|fx\d|cpu|可编程", re.I)),
    ("软启动器", re.compile(r"软启|soft ?start|\bats\d|pstx?|\bpsr\d", re.I)),
    ("传感器/仪表", re.compile(r"传感|变送|仪表|sensor|transmitter", re.I)),
    ("HMI/触摸屏", re.compile(r"hmi|触摸屏|panelview|人机", re.I)),
]


def guess_category(text: str) -> str:
    """Device type for a series name/title; the drive default when nothing matches."""
    for cat, rx in _CAT_RX:
        if rx.search(text or ""):
            return cat
    return DEFAULT_CATEGORY


class KnowledgeBase:
    def __init__(self, data_dir: str | Path, fallback_dir: str | Path | None = None):
        self.data_dir = Path(data_dir)
        self.fallback_dir = Path(fallback_dir) if fallback_dir else None
        self._base_series: dict[str, dict] = {}
        self._base_entries: list[Entry] = []
        self._base_alias: dict[str, str] = {}
        self._base_ambiguous_aliases: set[str] = set()
        self._local: list[Entry] = []
        self._meta: dict[str, str] = {}  # series id -> device type chosen by the admin
        self.series: dict[str, dict] = {}
        self.entries: list[Entry] = []
        self._index: dict[str, list[Entry]] = {}
        self._alias: dict[str, str] = {}
        self._ambiguous_aliases: set[str] = set()
        self._catalog_series: dict[str, dict] = {}
        self.load()

    # ------------------------------------------------------------------ load
    def load(self) -> None:
        """(Re)read the manual files in data_dir; entries added by the admin are kept."""
        self._base_series, self._base_entries, self._base_alias = {}, [], {}
        self._base_ambiguous_aliases = set()
        files = {p.name: p for p in self.fallback_dir.glob("*.psv")} if self.fallback_dir and self.fallback_dir.is_dir() else {}
        files.update({p.name: p for p in self.data_dir.glob("*.psv")})  # an external file overrides the bundled one
        for name in sorted(files):
            self._load_file(files[name])
        self._catalog_series = self._load_catalog_series()
        self._rebuild()
        log.info("knowledge base: %d series, %d entries", len(self.series), len(self.entries))

    def set_local(self, entries: list[Entry]) -> None:
        """Replace the entries the admin entered on site (they are listed before the manual ones)."""
        self._local = list(entries)
        self._rebuild()

    def set_categories(self, meta: dict[str, str]) -> None:
        self._meta = {k: v for k, v in (meta or {}).items() if v in CATEGORIES}
        self._rebuild()

    def canonical_series(self, text: str) -> str:
        """Existing series id for the text, or the text itself (upper-case) for a new series."""
        return self.resolve_series(text) or (text or "").strip().upper()[:40]

    def _catalog_path(self, relative: str) -> Path | None:
        for root in (self.data_dir, self.fallback_dir):
            if root is None:
                continue
            candidate = root / relative
            if candidate.is_file():
                return candidate
        return None

    def _load_catalog_series(self) -> dict[str, dict]:
        """Load model aliases and public-case counts without pretending they are manual fault entries."""
        catalog_path = self._catalog_path("drive_models_catalog.json")
        if catalog_path is None:
            return {}
        try:
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("drive model catalog unavailable: %s", exc)
            return {}

        case_counts: Counter = Counter()
        known_case_series: set[str] = set()
        case_brands: dict[str, set[str]] = {}
        cases_path = self._catalog_path("cases/public_inverter_cases.jsonl")
        if cases_path:
            try:
                for raw in cases_path.read_text(encoding="utf-8").splitlines():
                    if not raw.strip():
                        continue
                    item = json.loads(raw)
                    series = str(item.get("series", "")).strip()
                    if series:
                        case_counts[series] += 1
                        known_case_series.add(series)
                        brand = str(item.get("brand", "")).strip()
                        if brand:
                            case_brands.setdefault(series, set()).add(brand)
            except (OSError, ValueError) as exc:
                log.warning("public case counts unavailable for model selector: %s", exc)

        out: dict[str, dict] = {}
        for item in catalog.get("equipment", []):
            if not isinstance(item, dict):
                continue
            brand = str(item.get("brand", "")).strip()
            raw_series = str(item.get("series", "")).strip()
            if not raw_series or any(marker in raw_series for marker in ("其他型号", "待补充", "具体系列待")):
                continue
            raw_norm = norm(raw_series)

            # Reuse the canonical series used by searchable public cases where
            # a longer catalog label describes the same family (e.g. MICROMASTER MM440).
            matched_cases = {
                case_series for case_series in known_case_series
                if norm(case_series) in raw_norm or raw_norm in norm(case_series)
                or ("gh180" in raw_norm and "gh180" in norm(case_series))
            }
            if len(matched_cases) == 1:
                canonical = next(iter(matched_cases))
            else:
                base_matches = [
                    (alias, sid) for alias, sid in self._base_alias.items()
                    if alias and alias in raw_norm
                ]
                if base_matches:
                    longest = max(len(alias) for alias, _ in base_matches)
                    ids = {sid for alias, sid in base_matches if len(alias) == longest}
                    canonical = next(iter(ids)) if len(ids) == 1 else raw_series
                else:
                    canonical = raw_series
                    # Product names in the fleet catalog often include a family
                    # prefix; normalize only well-known, unambiguous identifiers.
                    for pattern in (r"MM\s?\d{3}", r"G1[12]0C?", r"ACS\s?\d{3,4}", r"FC\s?\d{3}", r"MD\d{3}[A-Z]?", r"GD\d{2,3}[A-Z]?"):
                        match = re.search(pattern, raw_series, re.I)
                        if match:
                            canonical = re.sub(r"[\s-]+", "", match.group(0)).upper()
                            break

            count = case_counts.get(canonical, 0)
            existing = out.get(canonical) or self._base_series.get(canonical)
            if existing:
                info = dict(existing)
                info["case_count"] = count
                out[canonical] = info
            else:
                out[canonical] = {
                    "id": canonical,
                    "title": f"{brand} {canonical}".strip(),
                    "source": "现场型号目录 / 公开案例库",
                    "brand": brand,
                    "count": 0,
                    "case_count": count,
                    "category": "变频器",
                }
            out[canonical]["case_count"] = max(out[canonical].get("case_count", 0), count)
            out[canonical].setdefault("aliases", [])
            out[canonical]["aliases"].append(raw_series)
            # Add a short family identifier extracted from the catalog label.
            for pattern in (r"MM\s?\d{3}", r"G1[12]0C?", r"ACS\s?\d{3,4}", r"FC\s?\d{3}", r"MD\d{3}[A-Z]?", r"GD\d{2,3}[A-Z]?", r"PowerFlex\s?\d{2,3}"):
                match = re.search(pattern, raw_series, re.I)
                if match:
                    out[canonical]["aliases"].append(match.group(0))
        # Public archives can contain real series that are not in the current fleet catalog.
        # Keep those models selectable so users can reach their source-attributed cases.
        for case_series in sorted(known_case_series):
            if case_series in out:
                continue
            existing = self._base_series.get(case_series)
            brands = sorted(case_brands.get(case_series, set()))
            brand = brands[0] if len(brands) == 1 else (" / ".join(brands) if brands else "其他")
            if existing:
                info = dict(existing)
                info["case_count"] = case_counts.get(case_series, 0)
                if not info.get("brand") and brand:
                    info["brand"] = brand
                    info["title"] = f"{brand} {case_series}".strip()
            else:
                info = {
                    "id": case_series,
                    "title": f"{brand} {case_series}".strip(),
                    "source": "现场型号目录 / 公开案例库",
                    "brand": brand,
                    "count": 0,
                    "case_count": case_counts.get(case_series, 0),
                    "category": "变频器",
                }
            info.setdefault("aliases", [])
            info["aliases"].append(case_series)
            out[case_series] = info
        return out

    def _register_base_alias(self, alias: str, series_id: str) -> None:
        """Register a built-in manual alias without allowing a later file to overwrite a conflict."""
        key = norm(alias)
        if not key or key in self._base_ambiguous_aliases:
            return
        existing = self._base_alias.get(key)
        if existing and existing != series_id:
            self._base_alias.pop(key, None)
            self._base_ambiguous_aliases.add(key)
        else:
            self._base_alias[key] = series_id

    def _register_alias(self, alias: str, series_id: str) -> None:
        key = norm(alias)
        if not key or key in self._ambiguous_aliases:
            return
        existing = self._alias.get(key)
        if existing and existing != series_id:
            self._alias.pop(key, None)
            self._ambiguous_aliases.add(key)
        else:
            self._alias[key] = series_id

    def _rebuild(self) -> None:
        self.series = {k: dict(v) for k, v in self._base_series.items()}
        self._alias = dict(self._base_alias)
        self._ambiguous_aliases = set(self._base_ambiguous_aliases)
        self.entries, self._index = [], {}
        from .extract import guess_brand  # late import: extract imports this module

        for sid, catalog_info in self._catalog_series.items():
            info = dict(catalog_info)
            info.pop("aliases", None)
            if sid not in self.series:
                self.series[sid] = info
            for alias in catalog_info.get("aliases", []):
                self._register_alias(alias, sid)
            self._register_alias(sid, sid)

        for e in self._local:
            if e.series not in self.series:
                self.series[e.series] = {
                    "id": e.series,
                    "title": e.series,
                    "source": "现场录入 / 手册自动提取",
                    "brand": "",
                    "count": 0,
                    "case_count": 0,
                }
                self._register_alias(e.series, e.series)
            info = self.series[e.series]
            if not info["brand"] and info["source"].startswith("现场录入"):
                brand = e.brand or guess_brand(e.series)
                if brand:
                    info["brand"] = brand
                    info["title"] = f"{brand} {e.series}"
        for sid, info in self.series.items():
            info["category"] = self._meta.get(sid) or info.get("category") or guess_category(f"{sid} {info.get('title', '')}")
            info.setdefault("case_count", 0)
        for e in self._local + self._base_entries:
            self.entries.append(e)
            self._index.setdefault(norm(e.code), []).append(e)
            self.series[e.series]["count"] += 1

    def _load_file(self, path: Path) -> None:
        meta: dict[str, str] = {}
        rows: list[list[str]] = []
        for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#"):
                key, _, value = line[1:].partition(":")
                meta[key.strip().lower()] = value.strip()
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) != 5:
                log.warning("%s:%d skipped (expected 5 fields)", path.name, lineno)
                continue
            rows.append(parts)

        series_id = meta.get("series", path.stem).upper()
        info = {
            "id": series_id,
            "title": meta.get("title", series_id),
            "source": meta.get("source", ""),
            "brand": meta.get("brand", ""),
            "category": meta.get("category", ""),
            "count": 0,
        }
        self._base_series[series_id] = info
        self._register_base_alias(series_id, series_id)
        for alias in meta.get("aliases", "").split(","):
            if alias.strip():
                self._register_base_alias(alias, series_id)

        for code_field, name, cause, remedy, reset in rows:
            for code in code_field.split("/"):
                code = code.strip()
                if code:
                    self._base_entries.append(Entry(series_id, code, name, cause, remedy, reset, info["source"], brand=info["brand"]))

    # ---------------------------------------------------------------- series
    def resolve_series(self, text: str) -> str | None:
        """Map user text such as 'atv630' or 'ATV 12' to a series id."""
        n = norm(text or "")
        if not n:
            return None
        if n in self._ambiguous_aliases:
            return None
        if n in self._alias:
            return self._alias[n]
        # A model string may contain a shorter family alias (ATV61 inside ATV610).
        # Prefer the most specific aliases, but do not silently choose one when the
        # input explicitly contains two different models (e.g. "ATV610 / ATV900").
        hits = [(alias, sid) for alias, sid in self._alias.items() if alias and alias not in self._ambiguous_aliases and alias in n]
        if not hits:
            return None
        specific = [
            (alias, sid) for alias, sid in hits
            if not any(len(other) > len(alias) and alias in other for other, _ in hits)
        ]
        series_ids = {sid for _, sid in specific}
        return next(iter(series_ids)) if len(series_ids) == 1 else None

    def series_list(self) -> list[dict]:
        return [dict(s) for s in self.series.values()]

    # ---------------------------------------------------------------- lookup
    def lookup(self, code: str, series: str | None = None, strict: bool = False) -> list[Entry]:
        """Look up an exact code; strict=True never leaks another series into a selected model."""
        found = self._index.get(norm(code), [])
        if series:
            hit = [e for e in found if e.series == series]
            if hit or strict:
                return hit
        return list(found)

    def extract_codes(
        self, text: str, series: str | None = None, *, allow_bare_numbers: bool = True
    ) -> tuple[list[str], list[str]]:
        """Find exact/fuzzy codes, optionally constrained to one selected series.

        A code known globally but absent from the selected series is not reinterpreted
        as a typo of a different code in that series.
        """
        exact: list[str] = []
        approx: list[str] = []
        seen: set[str] = set()
        keys = [
            key for key, entries in self._index.items()
            if not series or any(entry.series == series for entry in entries)
        ]
        source_text = text or ""
        for match in _TOKEN_RE.finditer(source_text):
            token = match.group(0)
            n = norm(token)
            if n.isdigit() and not allow_bare_numbers:
                prefix = source_text[max(0, match.start() - 20):match.start()]
                # Require an explicit code/alarm label immediately before the
                # number; "故障发生12分钟" is ordinary symptom text, not code 12.
                if not re.search(
                    r"(?:故障代码|故障码|报警代码|报警码|故障|报警|fault(?:\s+code)?|alarm(?:\s+code)?|error(?:\s+code)?|code)\s*[:：#-]?\s*$",
                    prefix,
                    re.I,
                ):
                    continue
            if n in seen:
                continue
            seen.add(n)
            if n in self._index:
                hits = self._index[n]
                # Preserve exact recognition globally so the API can explain that the
                # selected model has no such code; strict lookup prevents cross-series leakage.
                exact.append(hits[0].code)
                continue
            if len(n) < 3 or n.isdigit():
                continue  # never fuzzy-match numbers: 2311 is not a typo of 2310
            if "." in token:
                # Dot-delimited subcodes carry identity (for example E002.1).
                # If that exact subcode is unknown, never rewrite it to a nearby
                # base code such as E002; keep it unknown for case/document lookup.
                continue
            # A duplicated adjacent character is a common typing slip (OCFF -> OCF).
            # Prefer this deterministic correction before fuzzy ranking; it cannot
            # choose between two different catalogue codes.
            collapsed = re.sub(r"(.)\1+", r"\1", n)
            if collapsed != n and collapsed in keys and collapsed not in seen:
                scoped = [entry for entry in self._index[collapsed] if not series or entry.series == series]
                if scoped:
                    seen.add(collapsed)
                    approx.append(scoped[0].code)
                continue
            ranked = sorted(
                ((difflib.SequenceMatcher(None, n, key).ratio(), key) for key in keys),
                key=lambda item: (-item[0], item[1]),
            )
            # Only suggest a correction when the best candidate is sufficiently
            # similar AND clearly better than the runner-up. Similar fault codes
            # can describe different electrical faults; a tie must not be guessed.
            if ranked and ranked[0][0] >= 0.8:
                best_ratio, best_key = ranked[0]
                second_ratio = ranked[1][0] if len(ranked) > 1 else 0.0
                if best_ratio - second_ratio >= 0.02 and best_key not in seen:
                    scoped = [entry for entry in self._index[best_key] if not series or entry.series == series]
                    if scoped:
                        seen.add(best_key)
                        approx.append(scoped[0].code)
        return exact, approx

    def search_text(self, query: str, series: str | None = None, limit: int = 5) -> list[Entry]:
        """Rank fault entries from Chinese or English symptoms, without requiring an exact fault code."""
        raw = re.sub(r"\s+", "", (query or "").lower())
        if not raw or limit <= 0:
            return []

        # Everyday workshop wording often differs from the wording used in manuals.
        synonyms = {
            "过流": ("过电流", "电流过大"),
            "过电流": ("过流", "电流过大"),
            "电流过大": ("过电流", "过流"),
            "过压": ("过电压", "电压过高"),
            "过电压": ("过压", "电压过高"),
            "欠压": ("欠电压", "电压偏低", "电压过低"),
            "欠电压": ("欠压", "电压偏低", "电压过低"),
            "电压偏低": ("欠电压", "欠压", "电压过低"),
            "电压过低": ("欠电压", "欠压", "电压偏低"),
            "发烫": ("过热", "温度过高"),
            "发热": ("过热", "温度过高"),
            "温度高": ("过热", "温度过高"),
            "过热": ("温度过高", "发热"),
            "通讯": ("通信", "通信故障"),
            "通信": ("通讯", "通信故障"),
        }
        phrases = [raw]
        for source, targets in synonyms.items():
            if source in raw:
                phrases.extend(targets)

        # Input-side and output-side phase loss are different electrical faults.
        # Do not expand an explicitly directional query into the opposite side:
        # "输入端缺相" must not receive the same synonym terms as "输出端缺相".
        input_phase_cues = ("输入", "进线", "电源侧", "电源缺相", "input", "line side", "mains side")
        output_phase_cues = ("输出", "出线", "电机侧", "电机缺相", "output", "motor side")
        has_input_phase_context = any(cue in raw for cue in input_phase_cues)
        has_output_phase_context = any(cue in raw for cue in output_phase_cues)
        if "缺相" in raw or "phase loss" in raw:
            if has_input_phase_context and not has_output_phase_context:
                phrases.extend(("输入缺相", "进线缺相", "电源侧缺相", "input phase loss", "line side phase loss"))
            elif has_output_phase_context and not has_input_phase_context:
                phrases.extend(("输出缺相", "出线缺相", "电机侧缺相", "output phase loss", "motor side phase loss"))
            else:
                # A generic or mixed-side query should retain both candidates;
                # it must not arbitrarily select an input/output diagnosis.
                phrases.extend((
                    "输入缺相", "进线缺相", "电源侧缺相",
                    "输出缺相", "出线缺相", "电机侧缺相",
                ))

        # Input/line-side short circuits and output/motor-cable short circuits
        # also have different causes and checks. A generic "短路" query should
        # keep both candidates; a directional query must not add the opposite side.
        input_short_cues = (
            "输入", "进线", "电源侧", "电源线", "输入电缆",
            "input", "line side", "mains side",
        )
        output_short_cues = (
            "输出", "出线", "电机侧", "电机电缆", "电机线",
            "output", "motor side", "motor cable",
        )
        has_input_short_context = any(cue in raw for cue in input_short_cues)
        has_output_short_context = any(cue in raw for cue in output_short_cues)
        if "短路" in raw or "short circuit" in raw:
            if has_input_short_context and not has_output_short_context:
                phrases.extend((
                    "输入短路", "进线短路", "电源侧短路", "输入电缆短路",
                    "input short circuit", "line side short circuit",
                ))
            elif has_output_short_context and not has_input_short_context:
                phrases.extend((
                    "输出短路", "出线短路", "电机侧短路", "电机电缆短路",
                    "output short circuit", "motor cable short circuit",
                ))
            else:
                # Without a clear side, do not make a directional guess.
                phrases.extend((
                    "输入短路", "进线短路", "电源侧短路",
                    "输出短路", "出线短路", "电机电缆短路",
                ))
        # Undervoltage can describe an input-supply problem or a low DC-link
        # condition. They are related electrically, but they are not interchangeable
        # diagnoses: keep an explicitly named side prominent and leave generic queries
        # open to both categories. Brake-circuit faults remain a separate category.
        input_undervoltage_cues = (
            "输入", "进线", "电源侧", "主电源", "供电",
            "input", "mains", "lineside", "supply",
        )
        dc_bus_undervoltage_cues = (
            "直流母线", "直流总线", "母线", "dcbus", "dclink",
        )
        has_undervoltage_context = any(
            cue in raw for cue in (
                "欠压", "欠电压", "电压偏低", "电压过低", "低电压",
                "undervoltage", "lowvoltage",
            )
        )
        if has_undervoltage_context:
            has_input_undervoltage_context = any(cue in raw for cue in input_undervoltage_cues)
            has_dc_bus_undervoltage_context = any(cue in raw for cue in dc_bus_undervoltage_cues)
            input_undervoltage_phrases = (
                "输入欠压", "输入欠电压", "输入电压偏低", "输入电压过低",
                "进线欠压", "进线电压偏低", "电源侧欠压", "主电源欠压",
                "供电电压偏低", "inputundervoltage", "mainsundervoltage",
                "supplyvoltagelow",
            )
            dc_bus_undervoltage_phrases = (
                "直流母线欠压", "母线欠压", "直流总线欠压",
                "母线电压偏低", "直流母线电压偏低",
                "dcbusundervoltage", "dclinkundervoltage",
            )
            if has_input_undervoltage_context and not has_dc_bus_undervoltage_context:
                phrases.extend(input_undervoltage_phrases)
            elif has_dc_bus_undervoltage_context and not has_input_undervoltage_context:
                phrases.extend(dc_bus_undervoltage_phrases)
            else:
                # Generic or mixed descriptions should not be forced into one diagnosis.
                phrases.extend(input_undervoltage_phrases)
                phrases.extend(dc_bus_undervoltage_phrases)

        # Overvoltage can come from the incoming grid or from regenerated energy
        # raising the DC link. These conditions can produce a similar bus-voltage
        # reading, so use the stated supply side or operating stage to rank candidates;
        # leave a generic "过压" query open to both.
        input_overvoltage_cues = (
            "输入", "进线", "电网", "电源", "供电", "主电源",
            "input", "mains", "grid", "lineside", "supply",
        )
        dc_bus_overvoltage_cues = (
            "直流母线", "直流总线", "母线", "dcbus", "dclink",
            "减速", "再生", "回馈", "反拖", "制动",
            "regenerative", "deceleration", "braking",
        )
        has_overvoltage_context = any(
            cue in raw for cue in (
                "过压", "过电压", "电压过高", "电压升高",
                "overvoltage", "highvoltage",
            )
        )
        if has_overvoltage_context:
            has_input_overvoltage_context = any(cue in raw for cue in input_overvoltage_cues)
            has_dc_bus_overvoltage_context = any(cue in raw for cue in dc_bus_overvoltage_cues)
            input_overvoltage_phrases = (
                "输入过压", "输入过电压", "进线过压", "进线电压过高",
                "电网过压", "供电电源过压", "主电源过压", "电源电压过高",
                "inputovervoltage", "mainsovervoltage", "gridovervoltage",
            )
            dc_bus_overvoltage_phrases = (
                "直流母线过压", "直流母线过电压", "母线过压",
                "母线电压过高", "直流总线过压", "减速过压",
                "减速过电压", "再生过压", "回馈过压", "反拖过压",
                "制动过压", "dcbusovervoltage", "dclinkovervoltage",
                "regenerativeovervoltage", "decelerationovervoltage",
            )
            if has_input_overvoltage_context and not has_dc_bus_overvoltage_context:
                phrases.extend(input_overvoltage_phrases)
            elif has_dc_bus_overvoltage_context and not has_input_overvoltage_context:
                phrases.extend(dc_bus_overvoltage_phrases)
            else:
                # Generic or mixed descriptions should preserve both diagnostic paths.
                phrases.extend(input_overvoltage_phrases)
                phrases.extend(dc_bus_overvoltage_phrases)

        # "Overload" is not a single diagnosis: motor thermal overload,
        # process overload, drive thermal overload, and braking-resistor overload
        # have different causes and checks. Preserve a stated equipment/process
        # target; a generic query should keep all of the candidates available.
        motor_overload_cues = ("电机", "马达", "motor")
        drive_overload_cues = ("变频器", "驱动器", "逆变器", "drive", "inverter")
        process_overload_cues = ("过程", "工艺", "process")
        brake_overload_cues = ("制动电阻", "brakingresistor", "brakeresistor")
        has_overload_context = any(
            cue in raw for cue in (
                "过载", "超负荷", "过负荷", "负载过大", "负荷过大", "负荷过重",
                "overload", "overloaded",
            )
        )
        if has_overload_context:
            overload_groups = (
                (motor_overload_cues, (
                    "电机过载", "马达过载", "电机热过载", "电机负载过大",
                    "motoroverload",
                )),
                (drive_overload_cues, (
                    "变频器过载", "驱动器过载", "逆变器过载",
                    "变频器热过载", "变频器热状态超限",
                    "driveoverload", "inverteroverload",
                )),
                (process_overload_cues, (
                    "过程过载", "工艺过载", "过程负荷过大",
                    "processoverload",
                )),
                (brake_overload_cues, (
                    "制动电阻过载", "制动电阻热过载",
                    "brakingresistoroverload", "brakeresistoroverload",
                )),
            )
            matched_groups = [
                phrases_for_group for cues, phrases_for_group in overload_groups
                if any(cue in raw for cue in cues)
            ]
            if matched_groups:
                # A query mentioning multiple targets should retain each named path.
                for phrases_for_group in matched_groups:
                    phrases.extend(phrases_for_group)
            else:
                # Generic overload wording must not arbitrarily select one subsystem.
                for _, phrases_for_group in overload_groups:
                    phrases.extend(phrases_for_group)

        # Thermal alarms can originate from different subsystems. A motor PTC
        # event, an inverter power-stage overheat, a braking-unit thermal trip,
        # a braking-resistor thermal overload, and a cabinet thermal fault are
        # not interchangeable. Use an explicitly named target; keep generic heat
        # wording broad rather than guessing which component is hot.
        motor_thermal_cues = (
            "电机", "马达", "ptc", "热敏电阻", "绕组", "轴承",
            "motor", "stator", "winding", "bearing",
        )
        drive_thermal_cues = (
            "变频器", "驱动器", "逆变器", "igbt", "功率模块", "功率级",
            "afe", "整流器", "散热器", "drive", "inverter", "powerstage",
            "heatsink",
        )
        brake_unit_thermal_cues = (
            "制动单元", "制动模块", "brakingunit", "brakeunit",
        )
        brake_resistor_thermal_cues = (
            "制动电阻", "brakingresistor", "brakeresistor",
        )
        cabinet_thermal_cues = (
            "机柜", "柜体", "柜内", "机柜风机", "cabinet", "enclosure",
        )
        has_thermal_context = any(
            cue in raw for cue in (
                "过热", "发热", "发烫", "温度高", "温度过高",
                "overheat", "overheating", "overtemperature", "temperaturehigh",
            )
        )
        if has_thermal_context:
            thermal_groups = (
                (motor_thermal_cues, (
                    "电机过热", "电机温度过高", "电机发热", "PTC过热",
                    "绕组过热", "轴承温度过高", "motoroverheat",
                    "motortemperaturehigh",
                )),
                (drive_thermal_cues, (
                    "变频器过热", "驱动器过热", "逆变器过热", "IGBT过热",
                    "功率模块过热", "功率级过热", "IGBT结温过高", "IGBT温度过高", "功率级温度过高", "AFE模块过热",
                    "散热器温度过高", "driveoverheat", "inverteroverheat",
                    "powerstageoverheat",
                )),
                (brake_unit_thermal_cues, (
                    "制动单元过热", "制动模块过热", "制动单元温度过高",
                    "brakingunitoverheat", "brakeunitoverheat",
                )),
                (brake_resistor_thermal_cues, (
                    "制动电阻过热", "制动电阻热过载", "制动电阻温度过高",
                    "brakingresistoroverheat", "brakeresistoroverheat",
                )),
                (cabinet_thermal_cues, (
                    "机柜过热", "柜体过热", "柜内温度过高", "机柜温度过高",
                    "机柜风机故障", "cabinetoverheat", "enclosureoverheat",
                )),
            )
            matched_thermal_groups = [
                phrases_for_group for cues, phrases_for_group in thermal_groups
                if any(cue in raw for cue in cues)
            ]
            if matched_thermal_groups:
                # Mixed-target queries keep each explicitly mentioned thermal path.
                for phrases_for_group in matched_thermal_groups:
                    phrases.extend(phrases_for_group)
            else:
                # Generic overheating symptoms can refer to any monitored subsystem.
                for _, phrases_for_group in thermal_groups:
                    phrases.extend(phrases_for_group)

        # Communication failures have different diagnostic paths depending on
        # whether the link is an external fieldbus/network, an internal drive link,
        # an HMI/display terminal, or PC commissioning software. Do not turn an
        # explicitly named endpoint into a generic internal hardware fault.
        network_comms_cues = (
            "网络", "现场总线", "plc", "modbus", "canopen", "以太网",
            "ethernet", "profinet", "profibus", "fieldbus", "network",
        )
        internal_comms_cues = (
            "内部", "卡间", "控制板", "模块间", "internal",
            "controlboard", "optioncardinternal",
        )
        panel_comms_cues = (
            "面板", "图形终端", "显示终端", "hmi", "远程显示", "远程终端",
            "panel", "displayterminal", "graphicterminal",
        )
        pc_comms_cues = (
            "pc", "电脑", "somove", "powersuite", "调试软件", "上位机软件",
            "debugsoftware", "commissioningsoftware",
        )
        has_comms_disruption_context = any(
            cue in raw for cue in (
                "通信", "通讯", "掉线", "失联", "断连", "中断", "超时",
                "无法连接", "连不上", "丢包", "timeout", "disconnected",
                "offline", "connectionlost",
            )
        )
        if has_comms_disruption_context:
            comms_groups = (
                (network_comms_cues, (
                    "网络通信中断", "网络掉线", "现场总线通信中断",
                    "现场总线掉线", "PLC通信中断", "Modbus通信中断",
                    "Modbus通信超时", "CANopen通信中断", "以太网通信中断",
                    "EthernetIP通信中断", "PROFINET通信中断",
                    "fieldbuscommunicationloss", "networkcommunicationtimeout",
                )),
                (internal_comms_cues, (
                    "内部通信中断", "内部卡间通信故障", "控制板卡间通信中断",
                    "选件卡内部通信中断", "模块间通信中断",
                    "internalcommunicationerror", "internalcommunicationloss",
                )),
                (panel_comms_cues, (
                    "面板通信中断", "HMI通信中断", "显示终端通信中断",
                    "图形终端掉线", "远程显示终端断开",
                    "panelcommunicationtimeout", "hmicommunicationlost",
                    "displayterminaloffline",
                )),
                (pc_comms_cues, (
                    "PC通信中断", "电脑调试软件通信中断",
                    "调试软件通信中断", "调试软件掉线", "上位机软件通信超时",
                    "SoMove通信中断", "PowerSuite通信中断",
                    "pccommunicationtimeout", "somoveconnectionlost",
                )),
            )
            matched_comms_groups = [
                phrases_for_group for cues, phrases_for_group in comms_groups
                if any(cue in raw for cue in cues)
            ]
            if matched_comms_groups:
                # If multiple endpoints are named, retain every named diagnostic path.
                for phrases_for_group in matched_comms_groups:
                    phrases.extend(phrases_for_group)
            else:
                # Generic communication loss should not guess the failing link layer.
                for _, phrases_for_group in comms_groups:
                    phrases.extend(phrases_for_group)

        # "Cannot start" is a symptom, not a diagnosis. Only refine it when
        # the user also names a specific inhibit path: safety/STO, an external
        # fault/interlock, an input/main contactor or precharge circuit, or an
        # output contactor. A bare "won't start" must not guess which path failed.
        has_start_inhibit_context = any(
            cue in raw for cue in (
                "启动不了", "无法启动", "不能启动", "不允许启动", "无法运行",
                "不能运行", "运行不了", "不启动", "startfailure",
                "cannotstart", "wontstart", "startinhibit", "runinhibit",
            )
        )
        if has_start_inhibit_context:
            start_inhibit_groups = (
                (("stoa", "stob", "sto安全", "sto输入", "sto断开", "安全回路", "安全输入", "安全功能", "急停", "safe torque off", "safety input"), (
                    "STO安全输入故障", "STOA与STOB状态不一致",
                    "安全功能检测出错误", "安全联锁未满足", "急停安全回路动作",
                    "safetyinputfault", "safetytorqueoff",
                )),
                (("外部故障输入", "外部故障", "外部联锁", "外部设备", "etf", "external fault", "interlock"), (
                    "外部故障输入激活", "外部设备未就绪", "外部联锁未满足",
                    "外部检测出错误", "externalfaultinput", "externalinterlocknotready",
                )),
                (("输入接触器", "主接触器", "afe接触器", "input contactor", "main contactor"), (
                    "输入接触器动作超时", "主接触器反馈故障",
                    "AFE接触器反馈故障", "接触器反馈不匹配",
                    "inputcontactorfeedbackfault",
                )),
                (("预充电", "precharge"), (
                    "预充电故障", "预充电电阻损坏", "prechargefault",
                )),
                (("输出接触器", "电机接触器", "output contactor", "motor contactor"), (
                    "输出接触器打开错误", "输出接触器闭合错误",
                    "输出接触器反馈异常", "outputcontactoropenfault",
                    "outputcontactorclosefault",
                )),
            )
            for cues, phrases_for_group in start_inhibit_groups:
                if any(cue in raw for cue in cues):
                    phrases.extend(phrases_for_group)

        # Overspeed and encoder-feedback faults describe different conditions.
        # Separate a motor speed above its configured threshold from missing encoder
        # pulses, speed-estimation disagreement, load-following error, and a damaged
        # mechanical encoder coupling. A generic encoder fault remains multi-candidate.
        has_overspeed_context = any(
            cue in raw for cue in (
                "过速", "超速", "转速过高", "电机超速", "速度超过阈值",
                "overspeed", "motoroverspeed",
            )
        )
        if has_overspeed_context:
            phrases.extend((
                "电机过速", "电机超速", "速度超过阈值", "转速过高",
                "motoroverspeed", "overspeedthreshold",
            ))

        has_encoder_context = any(cue in raw for cue in ("编码器", "速度反馈", "测速反馈", "测得速度与估计速度", "测量速度与估算速度", "encoder", "speed feedback"))
        has_encoder_fault_context = has_encoder_context and any(
            cue in raw for cue in (
                "故障", "异常", "丢失", "断线", "无信号", "无脉冲", "偏差",
                "不一致", "不匹配", "断裂", "损坏", "fault", "error",
                "loss", "missing", "mismatch", "deviation", "disconnected",
            )
        )
        if has_encoder_fault_context:
            encoder_groups = (
                (("编码器反馈丢失", "编码器断线", "编码器无信号", "编码器无脉冲",
                  "速度反馈丢失", "无脉冲输入", "反馈脉冲丢失",
                  "encoder feedback loss", "encoder disconnected",
                  "encoder signal missing", "no pulse"), (
                    "编码器反馈丢失", "速度反馈丢失", "编码器脉冲信号缺失",
                    "无脉冲输入信号", "编码器断线", "encoder feedback loss",
                    "encoder signal missing", "missing encoder pulses",
                )),
                (("测得速度与估计速度", "测量速度与估算速度", "速度反馈偏差",
                  "编码器反馈偏差", "编码器反馈错误", "速度反馈异常",
                  "速度反馈不一致", "encoder mismatch", "speed feedback error",
                  "speed deviation"), (
                    "编码器反馈异常", "测得速度与估计速度偏差",
                    "测量速度与估算速度不一致", "编码器反馈与估算速度不一致",
                    "encoder feedback mismatch", "encoder speed deviation",
                )),
                (("输出频率与速度反馈", "负载不跟随", "斜坡未跟随",
                  "load not following", "slip error"), (
                    "负载不跟随", "输出频率与速度反馈不匹配",
                    "输出频率与速度反馈偏差", "斜坡跟随错误",
                    "load not following", "slip error",
                )),
                (("编码器机械耦合", "编码器机械联轴器", "编码器联轴器", "编码器机械连接",
                  "encoder coupling", "encoder connection"), (
                    "编码器机械连接故障", "编码器机械耦合故障",
                    "编码器联轴器断裂", "encoder coupling fault",
                )),
            )
            matched_encoder_groups = [
                phrases_for_group for cues, phrases_for_group in encoder_groups
                if any(cue in raw for cue in cues)
            ]
            if matched_encoder_groups:
                # A query that names a specific encoder failure should not receive
                # the synonym phrases for other failure modes.
                for phrases_for_group in matched_encoder_groups:
                    phrases.extend(phrases_for_group)
            else:
                # Broad "encoder fault" wording does not reveal which signal failed.
                for _, phrases_for_group in encoder_groups:
                    phrases.extend(phrases_for_group)

        # An analog reference that is electrically lost is different from a
        # valid zero-Hz setpoint or a configured frequency limit. Require explicit
        # signal-loss/low-current wording before adding 4-20 mA live-zero diagnostics.
        analog_reference_cues = (
            "4-20ma", "4–20ma", "4～20ma", "4~20ma", "模拟量输入",
            "模拟量给定", "模拟量信号", "ai1", "ai2", "ai3", "ai4", "ai5",
            "analoginput", "analogreference", "livezero",
        )
        analog_reference_fault_cues = (
            "丢失", "断线", "断开", "无信号", "低于阈值", "低于最小",
            "电流过低", "信号无效", "信号丢失", "输入异常",
            "signalloss", "signallost", "inputcurrentlow", "belowthreshold",
            "livezero", "missingcurrent", "openloop",
        )
        has_analog_reference_context = any(cue in raw for cue in analog_reference_cues)
        has_analog_reference_fault = any(cue in raw for cue in analog_reference_fault_cues)
        has_normal_analog_reference_context = any(
            cue in raw for cue in ("回路正常", "信号正常", "电流正常", "normalinput", "signalisnormal")
        )
        selected_analog_channel_ids: set[str] = set()
        if has_analog_reference_context and has_analog_reference_fault and not has_normal_analog_reference_context:
            analog_channels = (
                ("ai1", ("AI1 4-20mA信号丢失", "AI1输入信号丢失", "AI1电流低于阈值", "LFF1")),
                ("ai2", ("AI2 4-20mA信号丢失", "AI2输入信号丢失", "AI2电流低于阈值", "AI2输入故障", "LFF2", "AI2F")),
                ("ai3", ("AI3 4-20mA信号丢失", "AI3输入信号丢失", "AI3电流低于阈值", "LFF3")),
                ("ai4", ("AI4 4-20mA信号丢失", "AI4输入信号丢失", "AI4电流低于阈值", "LFF4")),
                ("ai5", ("AI5 4-20mA信号丢失", "AI5输入信号丢失", "AI5电流低于阈值", "LFF5")),
            )
            selected_analog_channel_ids = {
                cue for cue, _ in analog_channels if cue in raw
            }
            if selected_analog_channel_ids:
                # An explicit AI channel should rank only its own fault entries;
                # do not add generic phrases that can favor another channel.
                for cue, phrases_for_channel in analog_channels:
                    if cue in selected_analog_channel_ids:
                        phrases.extend(phrases_for_channel)
            else:
                # Without a channel number, keep all AI live-zero candidates.
                for _, phrases_for_channel in analog_channels:
                    phrases.extend(phrases_for_channel)
                phrases.extend((
                    "模拟量频率给定信号丢失", "4-20mA给定回路低于阈值",
                    "4-20mA输入电流低于最小阈值", "Live Zero", "Live Zero error",
                    "livezero", "livezeroerror", "analog reference signal loss",
                ))

        phrases = list(dict.fromkeys(phrases))

        stop_phrases = {
            "设备", "故障", "报警", "出现", "怎么办", "怎么", "请问", "这个", "那个",
            "启动", "停止", "按钮", "启动按钮", "停止按钮", "急停按钮", "端子", "接线",
            "电机", "变频器", "输入", "输出", "运行", "检查", "参数", "电源", "正常", "故障代码",
        }
        stop_terms = set(stop_phrases)
        for phrase in stop_phrases:
            for size in (2, 3):
                stop_terms.update(phrase[i:i + size] for i in range(len(phrase) - size + 1))

        def tokenize(value: str) -> set[str]:
            value = re.sub(r"\s+", "", (value or "").lower())
            found = set(re.findall(r"[a-z0-9]{2,}", value))
            for run in re.findall(r"[一-鿿]+", value):
                if len(run) == 2:
                    found.add(run)
                elif len(run) > 2:
                    found.update(run[i:i + 2] for i in range(len(run) - 1))
                    found.update(run[i:i + 3] for i in range(len(run) - 2))
            return found - stop_terms

        query_terms = set().union(*(tokenize(p) for p in phrases))
        if "fc360" in raw and "livezero" in raw:
            # Danfoss FC 360 uses alarm 2 for its manufacturer-specific Live Zero
            # condition. Prefer that named alarm path instead of generic Schneider
            # AI-channel LFF entries that share 4-20 mA low-current terminology.
            query_terms = tokenize("FC360 Live Zero错误")
        if selected_analog_channel_ids:
            # When the AI channel is explicit, suppress other channel IDs and
            # generic frequency-reference wording that may bias a different LFF row.
            query_terms.difference_update({"ai1", "ai2", "ai3", "ai4", "ai5"} - selected_analog_channel_ids)
            query_terms = {
                term for term in query_terms
                if "频率" not in term and "给定" not in term
            }
        if has_normal_analog_reference_context:
            # A confirmed healthy 4-20 mA loop must not match Live Zero merely
            # because the query repeats the current-loop or AI channel notation.
            query_terms.difference_update({
                "20ma", "ai1", "ai2", "ai3", "ai4", "ai5", "livezero",
                "频率", "频率给", "率给定", "给定", "频率给定", "给定值",
                "模拟量", "信号", "参考值",
            })
        if not query_terms:
            return []

        candidates = []
        document_terms: list[tuple[Entry, dict[str, set[str]], set[str]]] = []
        df: dict[str, int] = {}
        for e in self.entries:
            if series and e.series != series:
                continue
            if selected_analog_channel_ids:
                entry_text = f"{e.name} {e.cause} {e.remedy}".lower()
                entry_channels = {
                    f"ai{number}" for number in range(1, 6)
                    if re.search(rf"(?<![a-z0-9])ai{number}(?![a-z0-9])", entry_text)
                }
                # An explicit AI2 query must not be ranked against an entry that
                # explicitly documents AI1 only, even if both share 4-20 mA wording.
                if entry_channels and not (entry_channels & selected_analog_channel_ids):
                    continue
            fields = {
                "name": tokenize(e.name),
                "cause": tokenize(e.cause),
                "remedy": tokenize(e.remedy),
            }
            combined = fields["name"] | fields["cause"] | fields["remedy"]
            if not combined:
                continue
            document_terms.append((e, fields, combined))
            for term in combined:
                df[term] = df.get(term, 0) + 1

        total = max(1, len(document_terms))
        for e, fields, combined in document_terms:
            score = 0.0
            matched: set[str] = set()
            # Names are the strongest signal; causes and remedies provide supporting context.
            for field, weight in (("name", 3.0), ("cause", 2.0), ("remedy", 1.0)):
                overlap = query_terms & fields[field]
                matched.update(overlap)
                for term in overlap:
                    # Rare terms are more useful than generic words such as "电机" or "运行".
                    idf = 1.0 + math.log((total + 1) / (df.get(term, 0) + 1))
                    term_weight = 1.35 if len(term) >= 3 else 1.0
                    score += weight * term_weight * idf

            # Reward exact workshop wording when it appears as a contiguous phrase.
            # Previously only generated synonyms received this bonus, while the
            # user's literal phrase was omitted from phrases[1:].
            compact_fields = "".join(fields_text for fields_text in (e.name, e.cause, e.remedy)).lower()
            if len(raw) >= 2 and raw in compact_fields:
                score += 8.0
            for phrase in phrases[1:]:
                if len(phrase) >= 2 and phrase in compact_fields:
                    score += 4.0

            if matched and score > 0:
                candidates.append((score, len(matched), e))

        if not candidates:
            return []
        candidates.sort(key=lambda item: (-item[0], -item[1], item[2].series, item[2].code))
        best = candidates[0][0]
        # Do not pad the result with weak, accidental character overlaps.
        candidates = [item for item in candidates if item[0] >= max(1.5, best * 0.30)]
        return [e for _, _, e in candidates[:limit]]
