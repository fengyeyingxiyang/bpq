"""Writable site knowledge kept on disk: custom fault entries, notes, wiring/drawings, PDF manuals.

Layout under the local dir:
  entries.json                    custom fault entries added by the admin
  docs/<id>/meta.json             title, kind, series, codes, text, files[]
  docs/<id>/files/<stored name>   uploaded files (images are re-encoded, PDFs kept as is)
  docs/<id>/pages.json            text extracted from PDFs / text files, one item per page
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from collections import Counter
from pathlib import Path

from .kb import RESET_LABELS, Entry, norm

KINDS = {
    "wiring": "接线",
    "drawing": "图纸",
    "case": "现场案例",
    "manual": "手册",
    "note": "笔记",
}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
PDF_EXT = {".pdf"}
TEXT_EXT = {".txt", ".md", ".csv"}
MAX_PDF_PAGES = 2000

_CJK = re.compile(r"[一-鿿]+")
_LATIN = re.compile(r"[a-z0-9]{2,}")
_SERIES_SCOPE_SPLIT = re.compile(r"[/／,，、;；|+&]+")


def _series_scope_matches(document_series: str, selected_series: str, resolver=None) -> bool:
    """Whether a document tagged for one or more explicit series applies to the selection."""
    wanted = norm(selected_series or "")
    if not wanted:
        return True
    for part in _SERIES_SCOPE_SPLIT.split(str(document_series or "")):
        candidate = part.strip()
        if not candidate:
            continue
        if norm(candidate) == wanted:
            return True
        if callable(resolver):
            try:
                canonical = resolver(candidate)
            except (TypeError, ValueError):
                canonical = None
            if canonical and norm(canonical) == wanted:
                return True
    return False

# Short alphabetic identifiers (OBF/OCF/USF, etc.) are common abbreviations
# outside drive diagnostics. Require nearby code-label or fault-specific context
# before treating a body occurrence as an exact fault-code hit.
_SHORT_ALPHA_CODE_CONTEXT = re.compile(
    r"故障(?:代码|码)|报警(?:代码|码)|报警|跳闸|过电流|过流|电流过大|"
    r"过电压|过压|电压过高|欠电压|欠压|电压过低|短路|接地|"
    r"过热|过载|缺相|超速|堵转|直流母线|母线电压|制动|转矩|"
    r"overcurrent|overvoltage|undervoltage|overload|overheat|"
    r"short circuit|earth|ground|trip|fault code|alarm code|error code",
    re.I,
)


def _short_alpha_code_has_context(body: str, rx: re.Pattern) -> bool:
    for match in rx.finditer(body or ""):
        start = max(0, match.start() - 80)
        end = min(len(body), match.end() + 120)
        if _SHORT_ALPHA_CODE_CONTEXT.search(body[start:end]):
            return True
    return False


_CJK_GAP = re.compile(r"(?<=[一-鿿，。；：、（）【】「」])[ \t]+(?=[一-鿿，。；：、（）【】「」])")


def clean_text(text: str) -> str:
    """PDF extraction often puts spaces between Chinese characters; remove them so search works."""
    return _CJK_GAP.sub("", text or "")


def looks_garbled(text: str) -> bool:
    """True when extracted text is mostly junk (fonts without a Unicode map give private-use/replacement characters)."""
    chars = [c for c in text if not c.isspace()]
    if len(chars) < 200:
        return False
    good = sum(1 for c in chars if "一" <= c <= "鿿" or c.isascii() or c in "，。；：、（）【】「」°±×÷·—…“”‘’℃Ω")
    return good / len(chars) < 0.8


def terms(text: str) -> set[str]:
    """Search terms: CJK character bigrams + latin/number words (no external tokenizer needed)."""
    low = (text or "").lower()
    out: set[str] = set()
    for run in _CJK.findall(low):
        if len(run) == 1:
            out.add(run)
        else:
            out.update(run[i : i + 2] for i in range(len(run) - 1))
    out.update(_LATIN.findall(low))
    return out


def split_codes(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        raw = " ".join(str(x) for x in raw)
    # A slash separates alternate display forms such as "A2B3 / 2330".
    # Store the actual codes, not a standalone slash token.
    parts = re.split(r"[,，;；、/／\s]+", raw.strip())
    seen, out = set(), []
    for p in parts:
        p = p.strip()
        if p and norm(p) not in seen:
            seen.add(norm(p))
            out.append(p[:40])
    return out[:20]


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _safe_name(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).stem)[:40].strip("._") or "file"
    ext = Path(name).suffix.lower()
    return f"{uuid.uuid4().hex[:8]}_{stem}{ext}"


def _snippet(text: str, patterns: list[re.Pattern], size: int = 700) -> str:
    text = re.sub(r"[ \t]+", " ", text or "").strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    for rx in patterns:
        m = rx.search(text)
        if m:
            start = max(0, m.start() - size // 2)
            end = min(len(text), start + size)
            s = text[start:end]
            return ("…" if start else "") + s + ("…" if end < len(text) else "")
    return text[:size] + ("…" if len(text) > size else "")


PRIVATE_DIRS = ("undo", "_backups")
# data files this system writes into local/; a backup is recognised by holding any of them (or a docs/ or drawings/ folder)
BACKUP_FILES = {
    "entries.json", "candidates.json", "pages.json", "series_meta.json", "plans.json", "expert.json", "flows.json", "site.json",
    "equipment.json", "equipment_log.json", "drawings.json", "usage.json", "events.jsonl", "inbox_done.json", "manuals_catalog.json",
}


class StoreError(ValueError):
    """Bad input from the admin (message is safe to show)."""


class LocalStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        (self.root / "docs").mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._entries: list[dict] = []
        self._docs: dict[str, dict] = {}
        self._pages: dict[str, list[dict]] = {}
        self._items: list[dict] = []
        self._df: Counter = Counter()
        self._term_cache: dict[tuple, set] = {}
        self.inbox_status: dict = {"running": False, "last": []}
        self._load()

    # ------------------------------------------------------------------ load
    def _load(self) -> None:
        with self._lock:
            ep = self.root / "entries.json"
            if ep.is_file():
                try:
                    self._entries = json.loads(ep.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    self._entries = []
            self._docs, self._pages = {}, {}
            for meta_path in sorted((self.root / "docs").glob("*/meta.json")):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    self._docs[meta["id"]] = meta
                    pp = meta_path.parent / "pages.json"
                    self._pages[meta["id"]] = json.loads(pp.read_text(encoding="utf-8")) if pp.is_file() else []
                except (OSError, json.JSONDecodeError, KeyError):
                    continue
            self._reindex()

    def _reindex(self) -> None:
        items: list[dict] = []
        for doc_id, doc in self._docs.items():
            head = " ".join(
                [doc["title"], KINDS.get(doc["kind"], ""), doc.get("series", ""), " ".join(doc.get("codes", [])), doc.get("text", "")]
                + [f.get("summary", "") for f in doc.get("files", [])]
            )
            items.append({"doc_id": doc_id, "page": None, "file": None, "text": head, "terms": terms(head)})
            for pg in self._pages.get(doc_id, []):
                key = (doc_id, pg.get("file"), pg["page"], len(pg["text"]))
                t = self._term_cache.get(key)
                if t is None:
                    t = self._term_cache[key] = terms(pg["text"])
                items.append({"doc_id": doc_id, "page": pg["page"], "file": pg.get("file"), "text": pg["text"], "terms": t})
        self._items = items
        self._df = Counter()
        for it in items:
            self._df.update(it["terms"])

    # ----------------------------------------------------------------- inbox
    @property
    def inbox_dir(self) -> Path:
        return self.root / "inbox"

    def scan_inbox(self, resolve_series, catalog: list[dict] | None = None) -> list[dict]:
        """Import PDFs dropped into <local>/inbox (copy them there, no upload needed).

        The program, not the LLM, reads the file name: a name from the official catalog gives the exact title and
        series; otherwise the series is detected from the name (ATV320_..., ATV610-...). Files already imported
        (same content hash) are skipped, so scanning twice is safe. Returns one status dict per new file.
        """
        import hashlib

        by_file = {Path(c["url"]).name.lower(): c for c in (catalog or [])}
        done_path = self.root / "inbox_done.json"
        with self._lock:
            if self.inbox_status["running"]:
                return self.inbox_status["last"]
            self.inbox_status["running"] = True
        results: list[dict] = []
        try:
            self.inbox_dir.mkdir(parents=True, exist_ok=True)
            try:
                done = json.loads(done_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                done = {}
            for path in sorted(self.inbox_dir.iterdir()):
                if not path.is_file() or path.suffix.lower() not in PDF_EXT:
                    continue
                try:
                    data = path.read_bytes()
                    digest = hashlib.sha1(data).hexdigest()
                    if digest in done and done[digest] in self._docs:
                        continue
                    cat = by_file.get(path.name.lower())
                    stem = re.sub(r"[_\-]+", " ", path.stem).strip()
                    title = (cat["title"] if cat else stem)[:100]
                    series = (cat["series"] if cat else resolve_series(path.stem)) or ""
                    doc = self.create_doc(title, "manual", series, "", f"文件：{path.name}")
                    try:
                        info = self.add_file(doc["id"], path.name, data)
                    except Exception:
                        self.delete_doc(doc["id"])
                        raise
                    done[digest] = doc["id"]
                    _atomic_write(done_path, json.dumps(done))
                    note = "已导入"
                    if info.get("scanned"):
                        note = "扫描版 PDF，没有可检索文字"
                    elif info.get("garbled"):
                        note = "已导入，但文字疑似乱码，检索可能不准"
                    elif info.get("type") == "pdf":
                        note = f"已导入 {info.get('pages', 0)} 页"
                    results.append({"file": path.name, "title": title, "series": series, "ok": True, "message": note, "doc_id": doc["id"]})
                except Exception as exc:  # noqa: BLE001 - one bad file must not stop the rest
                    msg = str(exc) if isinstance(exc, StoreError) else exc.__class__.__name__
                    results.append({"file": path.name, "ok": False, "message": f"导入失败：{msg}"})
        finally:
            with self._lock:
                self.inbox_status = {"running": False, "last": results or self.inbox_status.get("last", [])}
        return results

    # --------------------------------------------------------------- entries
    @staticmethod
    def _clean_entry(data: dict) -> dict:
        def s(key: str, limit: int) -> str:
            return str(data.get(key, "") or "").strip()[:limit]

        out = {
            "series": s("series", 40),
            "code": s("code", 80),
            "name": s("name", 200),
            "cause": s("cause", 2000),
            "remedy": s("remedy", 3000),
            "reset": s("reset", 10),
            "brand": s("brand", 40),
            "source": s("source", 200),
            "auto": bool(data.get("auto")),  # extracted from a manual by the program, not typed by a person
            "doc_id": s("doc_id", 20),  # the manual an auto entry came from (lets the admin clear one manual's results)
            "case": bool(data.get("case")),  # a repair result recorded on site from the query page
            "reporter": s("reporter", 20),
            "hits": max(0, int(data.get("hits") or 0)),
            "pending": bool(data.get("pending")),  # a case waiting for the admin's approval: not shown in queries yet
        }
        if not out["code"]:
            raise StoreError("请填写故障代码")
        if not out["series"]:
            raise StoreError("请填写变频器系列（可填新的，如 ABB ACS550）")
        if not (out["name"] or out["cause"] or out["remedy"]):
            raise StoreError("名称、原因、处理办法至少填一项")
        if out["reset"] not in RESET_LABELS:
            out["reset"] = ""
        return out

    def list_entries(self) -> list[dict]:
        with self._lock:
            return [dict(e) for e in self._entries]

    def add_entry(self, data: dict) -> dict:
        with self._lock:
            entry = {"id": uuid.uuid4().hex[:8], **self._clean_entry(data), "created": int(time.time())}
            self._entries.append(entry)
            self._save_entries()
            return dict(entry)

    def update_entry(self, entry_id: str, data: dict) -> dict:
        with self._lock:
            for e in self._entries:
                if e["id"] == entry_id:
                    # fields the edit form does not send (brand, source, origin) must survive an edit
                    e.update(self._clean_entry({**e, **data}))
                    e["updated"] = int(time.time())
                    self._save_entries()
                    return dict(e)
        raise KeyError(entry_id)

    def delete_entry(self, entry_id: str) -> None:
        with self._lock:
            n = len(self._entries)
            self._entries = [e for e in self._entries if e["id"] != entry_id]
            if len(self._entries) == n:
                raise KeyError(entry_id)
            self._save_entries()

    def pop_auto_entries(self, doc_id: str = "", doc_title: str = "") -> list[dict]:
        """Remove entries that were extracted from a manual (all of them, or one manual's). Typed-in entries are kept.

        Entries adopted before doc_id was recorded are matched by their source text ("<manual title> 第N页（自动提取…").
        """
        with self._lock:
            def mine(e: dict) -> bool:
                if not e.get("auto"):
                    return False
                if not doc_id:
                    return True
                return e.get("doc_id") == doc_id or (not e.get("doc_id") and bool(doc_title) and str(e.get("source", "")).startswith(doc_title + " 第"))

            keep = [e for e in self._entries if not mine(e)]
            gone = [e for e in self._entries if mine(e)]
            if gone:
                self._entries = keep
                self._save_entries()
            return gone

    def restore_entries(self, items: list[dict]) -> int:
        """Put back entries that were removed (those whose id is already present are skipped)."""
        with self._lock:
            have = {e["id"] for e in self._entries}
            add = [e for e in items if e.get("id") and e["id"] not in have]
            if add:
                self._entries += add
                self._save_entries()
            return len(add)

    def approve_case(self, entry_id: str) -> dict:
        with self._lock:
            for e in self._entries:
                if e["id"] == entry_id and e.get("case"):
                    e["pending"] = False
                    e["updated"] = int(time.time())
                    self._save_entries()
                    return dict(e)
        raise KeyError(entry_id)

    def add_case(self, data: dict, review: bool = True) -> tuple[dict, bool]:
        """Record a repair result. The same cause for the same code is not stored twice: it counts as a confirmation.

        Returns (entry, is_new).
        """
        with self._lock:
            clean = self._clean_entry({**data, "case": True, "hits": 0, "pending": review})
            key = (norm(clean["series"]), norm(clean["code"]), norm(clean["cause"] + clean["remedy"]))
            for e in self._entries:
                if e.get("case") and (norm(e["series"]), norm(e["code"]), norm(e["cause"] + e["remedy"])) == key:
                    e["hits"] = int(e.get("hits") or 0) + 1
                    self._save_entries()
                    return dict(e), False
            entry = {"id": uuid.uuid4().hex[:8], **clean, "source": "现场案例", "created": int(time.time())}
            self._entries.append(entry)
            self._save_entries()
            return dict(entry), True

    def confirm_case(self, entry_id: str) -> dict:
        with self._lock:
            for e in self._entries:
                if e["id"] == entry_id and e.get("case") and not e.get("pending"):
                    e["hits"] = int(e.get("hits") or 0) + 1
                    self._save_entries()
                    return dict(e)
        raise KeyError(entry_id)

    def rename_series(self, src: str, dst: str) -> dict:
        """Move every local entry and document of series `src` to series `dst` (merge duplicates such as ACS 580 / ACS580)."""
        with self._lock:
            n_e = n_d = 0
            for e in self._entries:
                if e["series"] == src:
                    e["series"] = dst
                    n_e += 1
            if n_e:
                self._save_entries()
            for did, d in self._docs.items():
                if d.get("series") == src:
                    d["series"] = dst
                    self._save_doc(did)
                    n_d += 1
            if n_d:
                self._reindex()
            return {"entries": n_e, "docs": n_d}

    def set_brand(self, series: str, brand: str) -> int:
        with self._lock:
            n = 0
            for e in self._entries:
                if e["series"] == series:
                    e["brand"] = brand[:40]
                    n += 1
            if n:
                self._save_entries()
            return n

    def get_entry(self, entry_id: str) -> dict:
        with self._lock:
            for e in self._entries:
                if e["id"] == entry_id:
                    return dict(e)
        raise KeyError(entry_id)

    def _save_entries(self) -> None:
        _atomic_write(self.root / "entries.json", json.dumps(self._entries, ensure_ascii=False, indent=1))

    def entry_objects(self) -> list[Entry]:
        """Custom entries as KB entries (a code field like 'A/B' is expanded)."""
        out: list[Entry] = []
        with self._lock:
            for e in self._entries:
                if e.get("pending"):
                    continue  # not approved yet
                for code in e["code"].split("/"):
                    code = code.strip()
                    if code:
                        out.append(Entry(e["series"], code, e["name"], e["cause"], e["remedy"], e["reset"], e.get("source") or "现场录入", e["id"], "case" if e.get("case") else "auto" if e.get("auto") else "local", e.get("brand", ""), e.get("reporter", ""), int(e.get("hits") or 0), int(e.get("created") or 0)))
        return out

    # ------------------------------------------------------------------ docs
    def list_docs(self) -> list[dict]:
        with self._lock:
            docs = sorted(self._docs.values(), key=lambda d: -d.get("updated", 0))
            return [self._doc_view(d, brief=True) for d in docs]

    def get_doc(self, doc_id: str) -> dict:
        with self._lock:
            if doc_id not in self._docs:
                raise KeyError(doc_id)
            return self._doc_view(self._docs[doc_id])

    def _doc_view(self, doc: dict, brief: bool = False) -> dict:
        view = {
            "id": doc["id"],
            "title": doc["title"],
            "kind": doc["kind"],
            "kind_label": KINDS.get(doc["kind"], ""),
            "series": doc.get("series", ""),
            "codes": doc.get("codes", []),
            "updated": doc.get("updated", 0),
            "files": [
                {
                    "name": f["name"],
                    "orig": f.get("orig", f["name"]),
                    "type": f["type"],
                    "size": f.get("size", 0),
                    "pages": f.get("pages", 0),
                    "scanned": f.get("scanned", False),
                    "ocr": f.get("ocr", False),
                    "ocr_pages": f.get("ocr_pages", 0),
                    "has_summary": bool(f.get("summary")),
                    "url": f"/api/docs/{doc['id']}/files/{f['name']}",
                }
                for f in doc.get("files", [])
            ],
        }
        text = doc.get("text", "")
        view["text"] = (text[:120] + "…") if brief and len(text) > 120 else text
        return view

    def _check_meta(self, title: str, kind: str, text: str) -> tuple[str, str, str]:
        title, text = (title or "").strip()[:100], (text or "").strip()[:20000]
        if not title:
            raise StoreError("请填写标题")
        if kind not in KINDS:
            kind = "note"
        return title, kind, text

    def create_doc(self, title: str, kind: str, series: str, codes, text: str) -> dict:
        title, kind, text = self._check_meta(title, kind, text)
        doc_id = uuid.uuid4().hex[:10]
        now = int(time.time())
        doc = {
            "id": doc_id, "title": title, "kind": kind, "series": (series or "").strip()[:40],
            "codes": split_codes(codes), "text": text, "files": [], "created": now, "updated": now,
        }
        with self._lock:
            (self.root / "docs" / doc_id / "files").mkdir(parents=True, exist_ok=True)
            self._docs[doc_id], self._pages[doc_id] = doc, []
            self._save_doc(doc_id)
            self._reindex()
            return self._doc_view(doc)

    def doc_pages(self, doc_id: str) -> list[dict]:
        """Extracted text pages of a document: [{"page": n, "text": ..., "ocr": True when read by OCR}, ...]."""
        with self._lock:
            return [
                {"page": p["page"], "text": p["text"], **({"ocr": True} if p.get("ocr") else {})}
                for p in self._pages.get(doc_id, [])
            ]

    def blank_pages(self, doc_id: str) -> list[tuple[str, int]]:
        """(file name, page) of PDF pages that have (almost) no text, i.e. scanned pages."""
        with self._lock:
            return [
                (p["file"], p["page"])
                for p in self._pages.get(doc_id, [])
                if str(p.get("file", "")).lower().endswith(".pdf") and len(p["text"].strip()) < 20
            ]

    def set_ocr_pages(self, doc_id: str, file_name: str, texts: dict[int, str]) -> None:
        """Store OCR text for pages of one PDF and refresh the file's flags and the search index."""
        with self._lock:
            doc = self._docs.get(doc_id)
            if not doc:
                raise KeyError(doc_id)
            for p in self._pages.get(doc_id, []):
                if p.get("file") == file_name and p["page"] in texts:
                    p["text"], p["ocr"] = clean_text(texts[p["page"]].strip()), True
            mine = [p for p in self._pages.get(doc_id, []) if p.get("file") == file_name]
            chars = sum(len(p["text"]) for p in mine)
            for f in doc["files"]:
                if f["name"] == file_name:
                    f["scanned"] = bool(mine) and chars < 30 * len(mine)
                    f["ocr"] = True
                    f["ocr_pages"] = sum(1 for p in mine if p.get("ocr"))
            doc["updated"] = int(time.time())
            self._save_doc(doc_id)
            self._reindex()

    def page_info(self, doc_id: str, page: int) -> dict | None:
        with self._lock:
            for p in self._pages.get(doc_id, []):
                if p["page"] == page:
                    return {"page": page, "file": p.get("file", ""), "text": p["text"], "ocr": bool(p.get("ocr"))}
        return None

    def update_doc(self, doc_id: str, title: str, kind: str, series: str, codes, text: str) -> dict:
        title, kind, text = self._check_meta(title, kind, text)
        with self._lock:
            doc = self._docs.get(doc_id)
            if not doc:
                raise KeyError(doc_id)
            doc.update(title=title, kind=kind, series=(series or "").strip()[:40], codes=split_codes(codes), text=text, updated=int(time.time()))
            self._save_doc(doc_id)
            self._reindex()
            return self._doc_view(doc)

    def delete_doc(self, doc_id: str) -> None:
        with self._lock:
            if doc_id not in self._docs:
                raise KeyError(doc_id)
            shutil.rmtree(self.root / "docs" / doc_id, ignore_errors=True)
            self._docs.pop(doc_id, None)
            self._pages.pop(doc_id, None)
            self._reindex()

    def _save_doc(self, doc_id: str) -> None:
        base = self.root / "docs" / doc_id
        _atomic_write(base / "meta.json", json.dumps(self._docs[doc_id], ensure_ascii=False, indent=1))
        _atomic_write(base / "pages.json", json.dumps(self._pages.get(doc_id, []), ensure_ascii=False))

    # ----------------------------------------------------------------- files
    def add_file(self, doc_id: str, orig_name: str, data: bytes, summary: str = "") -> dict:
        ext = Path(orig_name).suffix.lower()
        if ext not in IMAGE_EXT | PDF_EXT | TEXT_EXT:
            raise StoreError(f"不支持的文件类型 {ext or '(无扩展名)'}：只能上传图片、PDF、txt/md/csv")
        if not data:
            raise StoreError("文件是空的")
        with self._lock:
            doc = self._docs.get(doc_id)
            if not doc:
                raise KeyError(doc_id)
            if len(doc["files"]) >= 30:
                raise StoreError("单条资料最多 30 个附件")

        info: dict = {"orig": Path(orig_name).name[:120], "size": len(data)}
        pages: list[dict] = []
        if ext in IMAGE_EXT:
            data, ext = self._reencode_image(data)
            info.update(type="image", size=len(data), summary=(summary or "").strip()[:6000])
        elif ext in PDF_EXT:
            pages = self._extract_pdf(data)
            chars = sum(len(p["text"]) for p in pages)
            sample = " ".join(p["text"] for p in pages[: min(len(pages), 400) : max(1, len(pages) // 40)])
            info.update(type="pdf", pages=len(pages), scanned=bool(pages) and chars < 30 * len(pages), garbled=looks_garbled(sample))
        else:
            text = data.decode("utf-8", errors="replace")
            pages = [{"page": 1, "text": text[:200000]}]
            info.update(type="text")

        name = _safe_name(orig_name)
        name = Path(name).stem + ext
        info["name"] = name
        with self._lock:
            doc = self._docs.get(doc_id)
            if not doc:
                raise KeyError(doc_id)
            fdir = self.root / "docs" / doc_id / "files"
            fdir.mkdir(parents=True, exist_ok=True)
            (fdir / name).write_bytes(data)
            doc["files"].append(info)
            for p in pages:
                self._pages[doc_id].append({"page": p["page"], "file": name, "text": p["text"]})
            doc["updated"] = int(time.time())
            self._save_doc(doc_id)
            self._reindex()
            return dict(info)

    @staticmethod
    def _reencode_image(data: bytes) -> tuple[bytes, str]:
        try:
            from PIL import Image, ImageOps

            img = Image.open(io.BytesIO(data))
            img = ImageOps.exif_transpose(img)
            img.thumbnail((2400, 2400))
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=88)
            return out.getvalue(), ".jpg"
        except Exception as exc:
            raise StoreError("无法识别这张图片，请换 JPG/PNG 格式") from exc

    @staticmethod
    def _extract_pdf(data: bytes) -> list[dict]:
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            pages = []
            for i, page in enumerate(reader.pages[:MAX_PDF_PAGES], 1):
                try:
                    text = page.extract_text() or ""
                except Exception:
                    text = ""
                pages.append({"page": i, "text": clean_text(text.strip())})
            return pages
        except Exception as exc:
            raise StoreError("无法读取这个 PDF（可能已加密或损坏）") from exc

    def set_file_summary(self, doc_id: str, name: str, summary: str) -> None:
        with self._lock:
            doc = self._docs.get(doc_id)
            if not doc:
                raise KeyError(doc_id)
            for f in doc["files"]:
                if f["name"] == name:
                    f["summary"] = summary.strip()[:6000]
                    self._save_doc(doc_id)
                    self._reindex()
                    return
        raise KeyError(name)

    def remove_file(self, doc_id: str, name: str) -> None:
        with self._lock:
            doc = self._docs.get(doc_id)
            if not doc:
                raise KeyError(doc_id)
            keep = [f for f in doc["files"] if f["name"] != name]
            if len(keep) == len(doc["files"]):
                raise KeyError(name)
            doc["files"] = keep
            self._pages[doc_id] = [p for p in self._pages.get(doc_id, []) if p.get("file") != name]
            try:
                (self.root / "docs" / doc_id / "files" / name).unlink()
            except OSError:
                pass
            doc["updated"] = int(time.time())
            self._save_doc(doc_id)
            self._reindex()

    def file_path(self, doc_id: str, name: str) -> tuple[Path, str]:
        """Path + media type of a stored file; looked up in the metadata, never built from user input."""
        with self._lock:
            doc = self._docs.get(doc_id)
            if doc:
                for f in doc["files"]:
                    if f["name"] == name:
                        ext = Path(name).suffix.lower()
                        media = {".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8", ".csv": "text/plain; charset=utf-8"}.get(ext, "image/jpeg")
                        return self.root / "docs" / doc_id / "files" / name, media
        raise KeyError(name)

    # ---------------------------------------------------------------- search
    def search(
        self,
        codes: list[str],
        text: str,
        series: str | None = None,
        limit: int = 5,
        params: list[str] | None = None,
        snippet_size: int = 700,
        series_resolver=None,
    ) -> list[dict]:
        """Find the most relevant documents/pages.

        codes   fault codes: an exact hit on a page is the strongest signal (more when it is a heading line)
        params  parameter names/codes taken from the matching fault entry (e.g. "LCT", "进线接触器动作超时"),
                which leads to the manual pages that explain the parameters named in the remedy
        text    free text (symptom, fault name) matched by weighted word overlap
        """
        params = [p.strip() for p in (params or []) if p and p.strip()][:12]
        with self._lock:
            if not self._docs:
                return []
            code_patterns = [
                (
                    c,
                    re.compile(r"(?<![A-Za-z0-9])" + re.escape(c) + r"(?![A-Za-z0-9])", re.I),
                    re.compile(r"(?m)^[\s\W]{0,6}" + re.escape(c) + r"(?![A-Za-z0-9])", re.I),
                )
                for c in codes if c
            ]
            code_params = [re.compile(r"(?<![A-Za-z0-9])" + re.escape(p) + r"(?![A-Za-z0-9])") for p in params if p.isascii()]
            name_params = [p for p in params if not p.isascii() and len(p) >= 3]
            ncodes = {norm(c) for c in codes if c}
            qterms = terms(text)
            # Chinese symptom queries are phrase-sensitive: bigram overlap alone
            # treats reordered/common fragments as equally relevant. Reward the
            # longest contiguous CJK phrase actually present on a page.
            cjk_phrases = [run for run in _CJK.findall((text or "").lower()) if len(run) >= 2]
            n_items = max(1, len(self._items))
            idf = {t: math.log(1 + n_items / (1 + self._df.get(t, 0))) for t in qterms}
            total_w = sum(idf.values()) or 1.0
            avg_len = sum(len(it["terms"]) for it in self._items) / n_items or 1.0
            local_kinds = {"wiring", "drawing", "case", "note"}

            best: dict[tuple[str, object], tuple[float, dict]] = {}
            for it in self._items:
                doc = self._docs[it["doc_id"]]
                doc_series = doc.get("series") or ""
                # A selected model is a hard scope: untagged documents remain
                # excluded, but documents explicitly tagged for several series
                # are eligible for each listed model (including known aliases).
                if series and (not doc_series or not _series_scope_matches(doc_series, series, series_resolver)):
                    continue
                body = it["text"]
                score = 0.0
                hits = []
                for code, rx, head_rx in code_patterns:
                    if not rx.search(body):
                        continue
                    # Short alphabetic codes are ambiguous in general documents.
                    # Accept body hits only when nearby text supports a fault
                    # interpretation; explicit structured metadata below remains exact.
                    if code.isalpha() and len(code) <= 4 and not _short_alpha_code_has_context(body, rx):
                        continue
                    hits.append(rx)
                    # An exact fault-code occurrence is much stronger than incidental
                    # symptom-word overlap; repeated mentions add only a small bonus.
                    score += 24 + min(len(rx.findall(body)) - 1, 4)
                    if head_rx.search(body):
                        score += 12
                metadata_code_hit = it["page"] is None and bool(ncodes & {norm(c) for c in doc.get("codes", [])})
                if metadata_code_hit:
                    score += 24
                p_hits = [rx for rx in code_params if rx.search(body)]
                name_param_hits = sum(1 for n in name_params if n in body)
                score += min(5 * len(p_hits), 15)
                score += min(4 * name_param_hits, 12)
                overlap = [t for t in qterms if t in it["terms"]]
                if cjk_phrases:
                    compact_body = re.sub(r"\s+", "", body.lower())
                    phrase_bonus = 0.0
                    for phrase in cjk_phrases:
                        if phrase in compact_body:
                            phrase_bonus += min(14.0, 5.0 + len(phrase) * 0.8)
                        else:
                            longest = 0
                            # Search longest contiguous query fragment first; this
                            # preserves word order without requiring exact full-sentence matches.
                            for width in range(len(phrase) - 1, 1, -1):
                                if any(phrase[i:i + width] in compact_body for i in range(len(phrase) - width + 1)):
                                    longest = width
                                    break
                            if longest:
                                phrase_bonus += min(8.0, longest * 0.65)
                    score += min(18.0, phrase_bonus)
                if len(overlap) >= 2:
                    ratio = sum(idf[t] for t in overlap) / total_w
                    if ratio >= 0.3:
                        # shorter pages that cover the same words are more focused
                        score += ratio * 8 * (1.0 + 0.3 * (avg_len / (avg_len + len(it["terms"])) - 0.5))
                if score <= 0:
                    continue
                if series and doc_series and norm(doc_series) == norm(series):
                    score += 3
                if doc["kind"] == "case":
                    # Local, ungraded plant cases retain their site-specific
                    # priority. Public cases are ranked by their source evidence.
                    case_meta = doc.get("text", "")
                    if "来源网站性质：第三方网站" in case_meta or "来源网站性质：社区资料" in case_meta:
                        score -= 20
                    elif "证据等级：A" in case_meta and "来源网站性质：厂家官方域名" in case_meta:
                        score += 3
                    elif "证据等级：B" in case_meta and "来源网站性质：厂家官方域名" in case_meta:
                        score += 1
                    elif "证据等级：" not in case_meta:
                        score += 4
                elif doc["kind"] in local_kinds:
                    score += 4  # local wiring/drawings/notes provide site-specific context
                key = (it["doc_id"], it["page"] if it["page"] is not None else "doc")
                best[key] = (score, {
                    "item": it,
                    "hits": hits + p_hits,
                    "param_match": bool(p_hits or name_param_hits),
                })

            # keep the best items per document, then the best documents
            per_doc: dict[str, list] = {}
            for (doc_id, _), (score, payload) in best.items():
                per_doc.setdefault(doc_id, []).append((score, payload))
            results: list[dict] = []
            for doc_id, lst in per_doc.items():
                lst.sort(key=lambda x: -x[0])
                for score, payload in lst[:3]:
                    doc, it = self._docs[doc_id], payload["item"]
                    results.append({
                        "doc_id": doc_id,
                        "title": doc["title"],
                        "kind": doc["kind"],
                        "kind_label": KINDS.get(doc["kind"], ""),
                        "series": doc.get("series", ""),
                        "page": it["page"],
                        "file": it["file"],
                        "score": round(score, 2),
                        "_param_match": payload["param_match"],
                        "snippet": _snippet(it["text"], payload["hits"], snippet_size),
                        "files": [
                            {"name": f["name"], "orig": f.get("orig", f["name"]), "type": f["type"],
                             "url": f"/api/docs/{doc_id}/files/{f['name']}"}
                            for f in doc["files"]
                            if f["type"] == "image" or f["name"] == it["file"]
                        ][:6],
                    })
            results.sort(key=lambda r: -r["score"])
            selected = self._dedupe_pages(results)
            for item in selected:
                item.pop("_param_match", None)
            return selected[:limit]

    @staticmethod
    def _dedupe_pages(results: list[dict]) -> list[dict]:
        """Drop weak results that are far below the best one, so the model is not fed filler."""
        if not results:
            return results
        top = results[0]["score"]
        return [
            r for r in results
            if r["score"] >= max(6.0, top * 0.35) or r.get("_param_match")
        ]

    def stats(self) -> dict:
        with self._lock:
            return {
                "entries": len(self._entries),
                "docs": len(self._docs),
                "pages": sum(len(p) for p in self._pages.values()),
            }

    # ---------------------------------------------------------------- backup
    def export_zip(self, dest: Path) -> None:
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            with self._lock:
                for p in self.root.rglob("*"):
                    if p.is_file() and not p.name.endswith(".tmp"):
                        rel = p.relative_to(self.root)
                        if len(rel.parts) == 1 and p.name in ("llm.json", "notify.json", "accounts.json"):
                            continue  # holds API keys; a backup zip gets copied around
                        if rel.parts[0] in PRIVATE_DIRS or (len(rel.parts) == 1 and p.name.startswith("audit")):
                            continue  # undo snapshots, automatic safety copies, audit log: not part of a backup
                        z.write(p, p.relative_to(self.root))

    def restore_zip(self, data: bytes, keep_copies: int = 3) -> dict:
        """Replace the local knowledge with the contents of a backup zip (made by export_zip).

        The current state is first saved as a zip in _backups/, so a wrong restore can itself be undone.
        """
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
            names = z.namelist()
        except zipfile.BadZipFile:
            raise StoreError("这不是有效的备份文件（zip）")
        good = [n for n in names if not n.endswith("/")]
        for n in good:
            parts = Path(n).parts
            if n.startswith(("/", "\\")) or ".." in parts or ":" in parts[0]:
                raise StoreError("备份文件里有不安全的路径，已拒绝")
        if not any(n in BACKUP_FILES or n.startswith("drawings/") or (n.startswith("docs/") and n.endswith("/meta.json")) for n in good):
            raise StoreError("这个 zip 里没有找到本系统的数据文件（词条、资料、设备台账、图纸、设置等），不像是本系统导出的备份")
        if sum(i.file_size for i in z.infolist()) > 4 * 1024**3:
            raise StoreError("备份文件解压后过大")
        with self._lock:
            safety = self.root / "_backups"
            safety.mkdir(exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.export_zip(safety / f"before-restore-{stamp}.zip")
            for old in sorted(safety.glob("before-restore-*.zip"))[:-keep_copies]:
                old.unlink(missing_ok=True)
            keep = {"llm.json", "notify.json", "accounts.json", "audit.jsonl", "audit.old.jsonl"}
            for p in list(self.root.iterdir()):
                if p.name in keep or p.name in PRIVATE_DIRS:
                    continue
                shutil.rmtree(p) if p.is_dir() else p.unlink(missing_ok=True)
            (self.root / "docs").mkdir(exist_ok=True)
            for n in good:
                parts = Path(n).parts
                if parts[0] in PRIVATE_DIRS or n in keep:
                    continue
                dest = self.root / n
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(n) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
            self._term_cache.clear()
            self._load()
        return {"entries": len(self._entries), "docs": len(self._docs), "safety_copy": f"before-restore-{stamp}.zip"}
