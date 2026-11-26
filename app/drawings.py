"""Equipment drawings: files (DWG/DXF/PDF/pictures) filed under equipment numbers, with preview copies.

Ordinary users only ever get *preview copies* (a resized picture, PDF pages as pictures, a DXF drawn to SVG);
the original file is served only when an admin sets the download switch or the caller is logged in to the admin page.
Nothing is deleted from disk: removing a drawing only hides it, and an old version stays in the version list.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import threading
import time
import uuid
from pathlib import Path

from .kb import norm

MAX_BYTES = 40 * 1024 * 1024
MAX_PDF_PAGES = 30
MAX_DXF_ENTITIES = 400_000
IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}
EXTS = IMAGE_EXTS | {"pdf", "dxf", "dwg"}
KINDS = ["一次回路图", "控制原理图", "接线图", "布置图", "铭牌/照片", "其他"]
PREVIEW_PX = 2400
PDF_PX = 1700
SVG_PX = 2400  # longest side of a DXF preview in pixels


class DrawingError(ValueError):
    pass


def split_tags(text) -> list[str]:
    """'251, 252、253' -> ['251','252','253'] (numbers are the usual tag, so only commas / newlines separate)."""
    if isinstance(text, (list, tuple)):
        parts = [str(x) for x in text]
    else:
        parts = re.split(r"[,，、;；\n]+", str(text or ""))
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        p = p.strip()[:40]
        if p and norm(p) not in seen:
            seen.add(norm(p))
            out.append(p)
    return out[:60]


def _ext(filename: str) -> str:
    return Path(filename or "").suffix.lower().lstrip(".")


def _check_content(ext: str, data: bytes) -> None:
    head = data[:2048]
    if ext == "pdf" and not data[:1024].lstrip().startswith(b"%PDF"):
        raise DrawingError("这不是有效的 PDF 文件")
    if ext == "dwg" and not re.match(rb"AC1[0-9]{3}", head):
        raise DrawingError("这不是有效的 DWG 文件（文件头不对）")
    if ext == "dxf" and not (head.startswith(b"AutoCAD Binary DXF") or b"SECTION" in head or b"\n0\n" in head.replace(b"\r", b"")):
        raise DrawingError("这不是有效的 DXF 文件")
    if ext in IMAGE_EXTS:
        from PIL import Image

        try:
            Image.open(io.BytesIO(data)).verify()
        except Exception:
            raise DrawingError("图片无法打开，文件可能已损坏")


# --------------------------------------------------------------------- previews
def _image_preview(data: bytes) -> tuple[bytes, str]:
    from PIL import Image, ImageOps

    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    im.thumbnail((PREVIEW_PX, PREVIEW_PX))
    out = io.BytesIO()
    if im.mode in ("RGBA", "LA", "P"):
        im.convert("RGBA").save(out, "PNG", optimize=True)
        return out.getvalue(), "image/png"
    im.convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue(), "image/jpeg"


def _pdf_open(data: bytes):
    import pypdfium2 as pdfium

    try:
        return pdfium.PdfDocument(data)
    except Exception:
        raise DrawingError("PDF 无法打开（可能加密或已损坏）")


def _pdf_pages(data: bytes) -> int:
    pdf = _pdf_open(data)
    try:
        return len(pdf)
    finally:
        pdf.close()


def _pdf_page_png(data: bytes, page: int) -> bytes:
    pdf = _pdf_open(data)
    try:
        if not 1 <= page <= len(pdf):
            raise DrawingError("没有这一页")
        pg = pdf[page - 1]
        w = max(pg.get_width(), 1.0)
        scale = max(1.0, min(PDF_PX / w, 4.0))
        img = pg.render(scale=scale).to_pil().convert("RGB")
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        return out.getvalue()
    finally:
        pdf.close()


def _aci_hex(entity, layers) -> str:
    from ezdxf import colors

    c = entity.dxf.color if entity.dxf.hasattr("color") else 256
    if c in (0, 256):  # BYBLOCK / BYLAYER
        try:
            c = abs(layers.get(entity.dxf.layer).color)
        except Exception:
            c = 7
    if c == 7 or c < 1 or c > 255:
        return "#e8e8e8"
    r, g, b = colors.aci2rgb(c)
    return f"#{r:02x}{g:02x}{b:02x}"


def _texts(doc, msp, limit: int = 20000):
    """(entity, text, insert x, y, height, rotation) for every TEXT / MTEXT, including those inside blocks."""
    out = []

    def walk(entities, depth):
        for e in entities:
            if len(out) >= limit:
                return
            t = e.dxftype()
            try:
                if t == "TEXT":
                    s = e.dxf.text
                    p = e.dxf.insert
                    ha, va = getattr(e.dxf, "halign", 0), getattr(e.dxf, "valign", 0)
                    if e.dxf.hasattr("align_point") and ha + va > 0:
                        p = e.dxf.align_point
                    anchor = ({1: "middle", 2: "end", 4: "middle"}.get(ha, "start"), {1: "alphabetic", 2: "central", 3: "hanging"}.get(va, "alphabetic") if ha != 4 else "central")
                    out.append((e, s, p.x, p.y, e.dxf.height, getattr(e.dxf, "rotation", 0.0), anchor))
                elif t == "MTEXT":
                    s = e.plain_text(split=False)
                    p = e.dxf.insert
                    rot = e.dxf.rotation if e.dxf.hasattr("rotation") else 0.0
                    ap = (e.dxf.attachment_point if e.dxf.hasattr("attachment_point") else 1) or 1
                    anchor = (("start", "middle", "end")[(ap - 1) % 3], ("hanging", "central", "alphabetic")[min((ap - 1) // 3, 2)])
                    out.append((e, s, p.x, p.y, e.dxf.char_height, rot, anchor))
                elif t == "INSERT" and depth < 4:
                    walk(e.virtual_entities(), depth + 1)
                    for a in getattr(e, "attribs", []):
                        p = a.dxf.insert
                        out.append((a, a.dxf.text, p.x, p.y, a.dxf.height, getattr(a.dxf, "rotation", 0.0), ("start", "alphabetic")))
            except Exception:
                continue

    walk(msp, 0)
    return out


def _fix_text(s: str) -> str:
    """A DXF without a proper code-page header is read as cp1252, which turns UTF-8 / GBK Chinese into mojibake; undo that."""
    if s.isascii():
        return s
    try:
        raw = s.encode("cp1252")
    except UnicodeEncodeError:
        return s
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return s


def _main_entities(msp) -> tuple[list, int]:
    """Drop stray objects far away from the body of the drawing (typically page frames scaled by thousands and left
    miles off in model space). Otherwise one of them shrinks the real drawing to a speck. Returns (kept, dropped)."""
    from ezdxf import bbox

    ents = list(msp)
    if not 20 <= len(ents) <= 60000:
        return ents, 0
    boxes = []
    for e in ents:
        try:
            b = bbox.extents([e], fast=True)
        except Exception:
            b = None
        boxes.append(b if b is not None and b.has_data else None)
    known = [b for b in boxes if b is not None]
    if len(known) < 20:
        return ents, 0
    stretch = []
    for axis in (0, 1):
        vals = sorted(b.center[axis] for b in known)
        k = max(1, math.ceil(len(vals) * 0.9))
        i = min(range(len(vals) - k + 1), key=lambda j: vals[j + k - 1] - vals[j])  # shortest stretch holding 90% of the objects
        stretch.append((vals[i], vals[i + k - 1]))
    margin = max(stretch[0][1] - stretch[0][0], stretch[1][1] - stretch[1][0], 1.0) * 2  # same margin both ways: a row of parallel lines has ~0 height
    window = [(lo - margin, hi + margin) for lo, hi in stretch]
    kept, dropped = [], 0
    for e, b in zip(ents, boxes):
        if b is None or all(b.extmax[a] >= window[a][0] and b.extmin[a] <= window[a][1] for a in (0, 1)):
            kept.append(e)
        else:
            dropped += 1
    return kept, dropped


def _dxf_svg(data: bytes) -> bytes:
    return _dxf_render(data)[0]


def _dxf_render(data: bytes) -> tuple[bytes, int]:
    """Draw a DXF to SVG on the server. Lines are rendered by ezdxf; text is added as real <text> so any Chinese
    font on the viewer's device is used (ezdxf's own text outlines show boxes when the server has no CJK font)."""
    import xml.etree.ElementTree as ET

    from ezdxf import recover
    from ezdxf.addons.drawing import Frontend, RenderContext, layout, svg
    from ezdxf.addons.drawing.config import Configuration, TextPolicy

    try:
        doc, _ = recover.read(io.BytesIO(data))
    except Exception as exc:
        raise DrawingError(f"DXF 无法读取：{exc}")
    msp = doc.modelspace()
    if len(msp) > MAX_DXF_ENTITIES:
        raise DrawingError("图纸太复杂，无法在线预览，请导出为 PDF 后上传")
    backend = svg.SVGBackend()
    kept, dropped = _main_entities(msp)
    Frontend(RenderContext(doc), backend, config=Configuration(text_policy=TextPolicy.IGNORE)).draw_entities(kept)
    texts = _texts(doc, kept)
    box = backend.player().bbox()
    for _e, s, x, y, h, _r, _a in texts:  # text is not part of the drawn box, so widen it or notes at the edge get cut off
        w = max((len(line) for line in (s or "").split("\n")), default=1) * (h or 1) * 1.0
        box.extend([(x, y - (h or 0)), (x + w, y + 2 * (h or 0))])
    if not box.has_data:
        raise DrawingError("图纸里没有可显示的内容")
    pad = max(box.size.x, box.size.y, 1.0) * 0.02
    box.extend([(box.extmin.x - pad, box.extmin.y - pad), (box.extmax.x + pad, box.extmax.y + pad)])
    root = backend.get_xml_root_element(layout.Page(0, 0), render_box=box)
    m = getattr(backend, "transformation_matrix", None)
    try:  # the backend writes the real drawing size in mm (a plant layout can be 65 m wide); give the browser a sane pixel size
        _, _, vw, vh = (float(x) for x in root.get("viewBox").split())
        thin = max(vw, vh) / SVG_PX * 1.4  # hairlines are ~0 units wide next to a 1,000,000-unit viewBox, so they vanish: floor at ~1.4 px

        def _floor(m):
            return f"stroke-width: {max(float(m.group(1)), thin):.1f}"

        for el in root.iter():
            if el.text and "stroke-width" in el.text:
                el.text = re.sub(r"stroke-width:\s*([0-9.eE+-]+)", _floor, el.text)
            if el.get("stroke-width"):
                el.set("stroke-width", f"{max(float(el.get('stroke-width')), thin):.1f}")
        root.set("width", str(SVG_PX if vw >= vh else max(200, round(SVG_PX * vw / vh))))
        root.set("height", str(SVG_PX if vh > vw else max(200, round(SVG_PX * vh / vw))))
    except Exception:
        pass
    if root.tag.endswith("svg") and len(root) and m is not None:
        ns = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") else ""
        g = ET.SubElement(root, f"{ns}g", {"font-family": "Microsoft YaHei, PingFang SC, Noto Sans CJK SC, SimSun, sans-serif"})
        layers = doc.layers
        try:  # the placement matrix already maps into viewBox units
            vb_h = float(root.get("viewBox").split()[3])
        except Exception:
            vb_h = 1000.0
        for e, s, x, y, h, rot, anchor in texts:
            s = _fix_text((s or "").replace("\r", "")).strip()
            if not s or not h:
                continue
            try:
                px, py, _ = m.transform((x, y, 0))
                dx, dy, _ = m.transform_direction((0, h, 0))
                size = math.hypot(dx, dy)
            except Exception:
                continue
            if size < vb_h * 0.0004 or size > vb_h * 0.5:
                continue
            ang = -float(rot or 0.0)
            lines = s.split("\n")[:12]
            t = ET.SubElement(g, f"{ns}text", {"x": f"{px:.2f}", "y": f"{py:.2f}", "font-size": f"{size:.2f}", "fill": _aci_hex(e, layers), "text-anchor": anchor[0], "dominant-baseline": anchor[1]})
            if ang:
                t.set("transform", f"rotate({ang:.2f} {px:.2f} {py:.2f})")
            for i, line in enumerate(lines):
                tspan = ET.SubElement(t, f"{ns}tspan", {"x": f"{px:.2f}", "dy": "0" if i == 0 else f"{size * 1.2:.2f}"})
                tspan.text = line[:200]
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), dropped


# --------------------------------------------------------------------- store
class Drawings:
    def __init__(self, root: str | Path):
        self.base = Path(root)
        self.dir = self.base / "drawings"
        self.index = self.base / "drawings.json"
        self._lock = threading.Lock()
        self._items: list[dict] = self._read()

    def _read(self) -> list[dict]:
        try:
            data = json.loads(self.index.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save(self) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        tmp = self.index.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._items, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.index)

    def reload(self) -> None:
        with self._lock:
            self._items = self._read()

    # ---------------------------------------------------------------- views
    @staticmethod
    def _ver(v: dict) -> dict:
        return {k: v.get(k) for k in ("v", "ext", "name", "size", "ts", "note", "preview", "pages", "error")}

    def _live(self) -> list[dict]:
        return [d for d in self._items if not d.get("deleted")]

    def view(self, rec: dict, full: bool = False) -> dict:
        cur = rec["versions"][-1]
        out = {"id": rec["id"], "title": rec["title"], "kind": rec.get("kind", ""), "tags": list(rec["tags"]), "current": self._ver(cur), "updated": rec.get("updated", 0)}
        if full:
            out["versions"] = [self._ver(v) for v in rec["versions"]]
        return out

    def list(self, full: bool = True) -> list[dict]:
        with self._lock:
            return [self.view(d, full) for d in sorted(self._live(), key=lambda d: -d.get("updated", 0))]

    def get(self, did: str) -> dict:
        with self._lock:
            for d in self._live():
                if d["id"] == did:
                    return d
        raise KeyError(did)

    def by_tag(self, tag: str) -> list[dict]:
        n = norm(tag)
        with self._lock:
            return [self.view(d) for d in self._live() if any(norm(t) == n for t in d["tags"])]

    def tags_matching(self, text: str) -> set[str]:
        """Normalized tags of the drawings whose name or type contains the text (people often know "主回路图", not the number)."""
        n = norm(text)
        if len(n) < 2:
            return set()
        with self._lock:
            return {norm(t) for d in self._live() if n in norm(d["title"] + d.get("kind", "")) for t in d["tags"]}

    def tags(self) -> dict[str, str]:
        """normalized tag -> tag as written, for every tag that has at least one drawing."""
        with self._lock:
            return {norm(t): t for d in self._live() for t in d["tags"]}

    def counts(self) -> dict[str, int]:
        with self._lock:
            c: dict[str, int] = {}
            for d in self._live():
                for t in d["tags"]:
                    c[norm(t)] = c.get(norm(t), 0) + 1
            return c

    # ---------------------------------------------------------------- changes
    def _make_version(self, did: str, n: int, filename: str, data: bytes, note: str) -> dict:
        ext = _ext(filename)
        if ext not in EXTS:
            raise DrawingError("支持的格式：DWG、DXF、PDF、图片（png/jpg/gif/webp/bmp）")
        if not data:
            raise DrawingError("文件是空的")
        if len(data) > MAX_BYTES:
            raise DrawingError(f"文件太大（上限 {MAX_BYTES // 1024 // 1024}MB）")
        _check_content(ext, data)
        ver = {"v": n, "ext": ext, "name": Path(filename).name[:120], "size": len(data), "ts": int(time.time()), "note": (note or "").strip()[:200], "sha": hashlib.sha256(data).hexdigest(), "preview": None, "pages": 0, "error": ""}
        d = self.dir / did
        d.mkdir(parents=True, exist_ok=True)
        (d / f"v{n}.{ext}").write_bytes(data)
        try:
            if ext in IMAGE_EXTS:
                ver["preview"], ver["pages"] = "image", 1
            elif ext == "pdf":
                pages = _pdf_pages(data)
                ver["preview"], ver["pages"] = "pdf", min(pages, MAX_PDF_PAGES)
            elif ext == "dxf":
                body, dropped = _dxf_render(data)
                (d / f"v{n}.svg").write_bytes(body)
                ver["preview"], ver["pages"] = "svg", 1
                if dropped:
                    ver["error"] = f"预览里没有画 {dropped} 个离图纸主体很远的对象（多半是放错位置的图框），不影响查看；原文件没有改动"
        except DrawingError as exc:
            if ext == "pdf":
                (d / f"v{n}.{ext}").unlink(missing_ok=True)
                raise
            ver["error"] = str(exc)
        except Exception as exc:  # a drawing ezdxf cannot handle is still stored, just without a preview
            ver["error"] = f"预览生成失败：{str(exc)[:80]}"
        if ext == "dwg":
            ver["error"] = "DWG 不能在线预览，请先转换为 DXF 再上传新版本"
        return ver

    def add(self, title: str, kind: str, tags, filename: str, data: bytes, note: str = "") -> dict:
        title = " ".join((title or "").split())[:80]
        tg = split_tags(tags)
        if not title:
            raise DrawingError("请填写图纸名称")
        if not tg:
            raise DrawingError("请填写设备编号（可以填多个，用逗号分开）")
        did = uuid.uuid4().hex[:8]
        ver = self._make_version(did, 1, filename, data, note)
        now = int(time.time())
        rec = {"id": did, "title": title, "kind": (kind or "").strip()[:20], "tags": tg, "versions": [ver], "created": now, "updated": now}
        with self._lock:
            self._items.append(rec)
            self._save()
            return self.view(rec, True)

    def _same_tags(self, tags: list[str]) -> list[dict]:
        want = {norm(t) for t in tags}
        with self._lock:
            return [d for d in self._live() if {norm(t) for t in d["tags"]} == want]

    def _ver_sha(self, did: str, ver: dict) -> str:
        if ver.get("sha"):
            return ver["sha"]
        try:  # uploaded before checksums were kept
            return hashlib.sha256((self.dir / did / f"v{ver['v']}.{ver['ext']}").read_bytes()).hexdigest()
        except OSError:
            return ""

    def add_smart(self, title: str, kind: str, tags, filename: str, data: bytes, note: str = "") -> tuple[dict, str]:
        """For batch uploads. Same file already stored for these equipment numbers -> nothing added ("skipped");
        same name and numbers but a different file -> a new version ("version"); otherwise a new drawing ("new")."""
        tg = split_tags(tags)
        t = " ".join((title or "").split())[:80]
        sha = hashlib.sha256(data).hexdigest()
        same = self._same_tags(tg) if tg else []
        for rec in same:
            if any(self._ver_sha(rec["id"], v) == sha for v in rec["versions"]):
                return self.view(rec, True), "skipped"
        for rec in same:
            if t and rec["title"] == t:
                return self.add_version(rec["id"], filename, data, note or "批量上传"), "version"
        return self.add(title, kind, tags, filename, data, note), "new"

    def add_version(self, did: str, filename: str, data: bytes, note: str = "") -> dict:
        rec = self.get(did)
        with self._lock:
            n = rec["versions"][-1]["v"] + 1
        ver = self._make_version(did, n, filename, data, note)
        with self._lock:
            rec["versions"].append(ver)
            rec["updated"] = int(time.time())
            self._save()
            return self.view(rec, True)

    def update(self, did: str, title: str, kind: str, tags) -> dict:
        title = " ".join((title or "").split())[:80]
        tg = split_tags(tags)
        if not title or not tg:
            raise DrawingError("图纸名称和设备编号都要填")
        rec = self.get(did)
        with self._lock:
            rec.update({"title": title, "kind": (kind or "").strip()[:20], "tags": tg, "updated": int(time.time())})
            self._save()
            return self.view(rec, True)

    def delete(self, did: str) -> dict:
        """Hide only; the files stay in local/drawings/<id>/ so nothing is lost by mistake."""
        rec = self.get(did)
        with self._lock:
            rec["deleted"] = int(time.time())
            self._save()
            return self.view(rec)

    # ---------------------------------------------------------------- files
    def _version(self, did: str, v: int | None) -> tuple[dict, dict]:
        rec = self.get(did)
        ver = rec["versions"][-1] if v is None else next((x for x in rec["versions"] if x["v"] == v), None)
        if ver is None:
            raise KeyError(did)
        return rec, ver

    def file(self, did: str, v: int | None = None) -> tuple[Path, str]:
        rec, ver = self._version(did, v)
        p = self.dir / did / f"v{ver['v']}.{ver['ext']}"
        if not p.is_file():
            raise KeyError(did)
        stem = Path(ver["name"]).stem or rec["title"]
        return p, f"{stem}.{ver['ext']}"

    def preview(self, did: str, v: int | None = None, page: int = 1) -> tuple[bytes, str]:
        _, ver = self._version(did, v)
        d = self.dir / did
        kind = ver.get("preview")
        if not kind:
            raise DrawingError(ver.get("error") or "这个文件没有预览")
        src = d / f"v{ver['v']}.{ver['ext']}"
        if kind == "svg":
            p = d / f"v{ver['v']}.svg"
            if not p.is_file():
                p.write_bytes(_dxf_svg(src.read_bytes()))
            return p.read_bytes(), "image/svg+xml"
        if kind == "image":
            p = d / f"v{ver['v']}.preview"
            if not p.is_file():
                body, media = _image_preview(src.read_bytes())
                p.write_bytes(body)
                (d / f"v{ver['v']}.preview.type").write_text(media)
            media = (d / f"v{ver['v']}.preview.type").read_text() if (d / f"v{ver['v']}.preview.type").is_file() else "image/jpeg"
            return p.read_bytes(), media
        page = max(1, min(int(page or 1), int(ver.get("pages") or 1)))
        p = d / f"v{ver['v']}.p{page}.png"
        if not p.is_file():
            p.write_bytes(_pdf_page_png(src.read_bytes(), page))
        return p.read_bytes(), "image/png"
