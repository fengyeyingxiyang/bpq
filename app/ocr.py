"""OCR for scanned manuals and photographed pages (optional; nothing here is needed unless a scan is uploaded).

Engines, first one found wins:
  - the `tesseract` program (install tesseract-ocr and the chi_sim language data), called as a subprocess;
  - the `rapidocr-onnxruntime` Python package (pip only, no system program).
PDF pages are rendered with `pypdfium2`.
"""
from __future__ import annotations

import io
import logging
import re
import shutil
import subprocess
import threading

log = logging.getLogger("ocr")

_CJK = "一-鿿，。；：、（）！？"
_CJK_GAP = re.compile(rf"(?<=[{_CJK}])[ \\t]+(?=[{_CJK}])")
_PUNCT = re.compile(rf"(?<=[{_CJK}])[ \t]*([:;,])[ \t]*(?=[{_CJK}A-Za-z0-9\n]|$)")
_lock = threading.Lock()
_rapid = None
_langs: set[str] | None = None


def _tesseract() -> str:
    return shutil.which("tesseract") or ""


def _tess_langs() -> set[str]:
    global _langs
    if _langs is None:
        try:
            out = subprocess.run([_tesseract(), "--list-langs"], capture_output=True, text=True, timeout=20).stdout
            _langs = {ln.strip() for ln in out.splitlines()[1:] if ln.strip()}
        except (OSError, subprocess.SubprocessError):
            _langs = set()
    return _langs


def _lang_arg() -> str:
    have = _tess_langs()
    want = [lang for lang in ("chi_sim", "eng") if lang in have]
    return "+".join(want) or "eng"


def engine() -> str:
    """'tesseract', 'rapidocr' or '' (no OCR available)."""
    if _tesseract():
        return "tesseract"
    try:
        import rapidocr_onnxruntime  # noqa: F401

        return "rapidocr"
    except ImportError:
        return ""


def can_render() -> bool:
    try:
        import pypdfium2  # noqa: F401

        return True
    except ImportError:
        return False


def status() -> dict:
    eng = engine()
    return {
        "engine": eng,
        "pdf": bool(eng) and can_render(),
        "images": bool(eng),
        "chinese": (eng == "rapidocr") or ("chi_sim" in _tess_langs() if eng == "tesseract" else False),
        "image_preview": can_render(),
    }


def _tidy(text: str) -> str:
    """OCR engines put spaces between Chinese characters; remove them, keep line breaks."""
    text = _CJK_GAP.sub("", text.replace("\r", ""))
    text = _PUNCT.sub(lambda m: {":": "：", ";": "；", ",": "，"}[m.group(1)], text)
    lines = [re.sub(r"[ \t]{2,}", " ", ln).rstrip() for ln in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def ocr_image(img) -> str:
    """PIL image -> text."""
    eng = engine()
    if eng == "tesseract":
        buf = io.BytesIO()
        img.convert("L").save(buf, format="PNG")
        proc = subprocess.run(
            [_tesseract(), "stdin", "stdout", "-l", _lang_arg(), "--psm", "6"],
            input=buf.getvalue(), capture_output=True, timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError("tesseract failed: " + proc.stderr.decode("utf-8", "replace")[:200])
        return _tidy(proc.stdout.decode("utf-8", "replace"))
    if eng == "rapidocr":
        global _rapid
        import numpy as np

        with _lock:
            if _rapid is None:
                from rapidocr_onnxruntime import RapidOCR

                _rapid = RapidOCR()
            result, _ = _rapid(np.array(img.convert("RGB")))
        rows = sorted(result or [], key=lambda r: (round(r[0][0][1] / 12), r[0][0][0]))
        lines: list[str] = []
        last_key = None
        for box, text, _score in rows:
            key = round(box[0][1] / 12)
            if key == last_key and lines:
                lines[-1] += " " + text
            else:
                lines.append(text)
            last_key = key
        return _tidy("\n".join(lines))
    raise RuntimeError("no OCR engine installed")


def ocr_bytes(data: bytes) -> str:
    from PIL import Image

    return ocr_image(Image.open(io.BytesIO(data)))


def pdf_page_count(data: bytes) -> int:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(data)
    try:
        return len(doc)
    finally:
        doc.close()


def render_page(data: bytes, index: int, scale: float = 3.0):
    """0-based page index -> PIL image (scale 3 is about 216 dpi, good for OCR; ~1.5 is enough to look at)."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(data)
    try:
        page = doc[index]
        try:
            return page.render(scale=scale).to_pil()
        finally:
            page.close()
    finally:
        doc.close()


def ocr_pdf_page(data: bytes, index: int) -> str:
    return ocr_image(render_page(data, index, 3.0))
