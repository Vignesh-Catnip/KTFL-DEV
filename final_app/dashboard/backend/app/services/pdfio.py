"""PDF -> images / text, and finding the original PDF of an invoice for the dashboard viewer."""
from __future__ import annotations

import base64
import io
import logging
import re
from pathlib import Path

import pymupdf

from ..config import get_settings


log = logging.getLogger("clearmatch.pdfio")

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp")


def is_image_name(name: str) -> bool:
    return str(name).lower().endswith(IMAGE_EXTS)


def _open(path: str | Path):
    """A PDF opens as it is. A photo / scan (jpg, png, tif ...) is first made readable: EXIF turn applied, a
    sideways phone photo (landscape - invoices are portrait) turned upright, and shrunk to IMAGE_MAX_SIDE
    pixels (a 12 MP photo at zoom 2 is a 100 MB picture the model cannot use). The file on disk is not changed."""
    p = str(path)
    if not is_image_name(p):
        return pymupdf.open(p)
    from PIL import Image, ImageOps
    cfg = get_settings()
    with Image.open(p) as raw:
        im = ImageOps.exif_transpose(raw)
        if cfg.image_autorotate and im.width > im.height * 1.1:
            # still landscape after the EXIF turn (the tag is missing or wrong, e.g. 180 on a sideways shot):
            # trust the pixels, not the tag - a phone held sideways saves the page turned 90 degrees anticlockwise
            im = raw.rotate(-90, expand=True)                 # 90 degrees clockwise
        im = im.convert("RGB")
        im.thumbnail((cfg.image_max_side, cfg.image_max_side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
    return pymupdf.open(stream=buf.getvalue(), filetype="jpg")


def _encode(pix, path) -> bytes:
    """PNG for PDFs (crisp text); JPEG for photos (a photo as PNG is 4 MB per page for nothing)."""
    return pix.tobytes("jpeg", jpg_quality=88) if is_image_name(str(path)) else pix.tobytes("png")


def page_count(path: str | Path) -> int:
    with _open(path) as doc:
        return doc.page_count


def main_page_images(path: str | Path) -> list[str]:
    """First pages of the invoice (header + line items) as base64 PNG."""
    return page_images(path, 0, get_settings().main_pages)


def page_images(path: str | Path, start: int, stop: int) -> list[str]:
    """Pages [start, stop) (0-based) rendered for the vision model."""
    cfg = get_settings()
    out = []
    with _open(path) as doc:
        for i in range(start, min(doc.page_count, stop)):
            pg = doc[i]
            # render so the LONGEST side is image_long_side pixels (small print on a 300 dpi scan needs ~2400 px;
            # the old fixed zoom 1.4 gave ~1150 px = unreadable GSTIN / amounts). Never below image_zoom.
            z = max(cfg.image_zoom, cfg.image_long_side / max(pg.rect.width, pg.rect.height))
            out.append(base64.b64encode(_encode(pg.get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False), path)).decode())
    return out


def band_images(path: str | Path, y0: float, y1: float, width_px: int = 2400, rotate: int = 0) -> list[str]:
    """A horizontal band (fractions of the page height) of the invoice pages at high resolution, base64 images."""
    cfg = get_settings()
    out = []
    with _open(path) as doc:
        for i in range(min(doc.page_count, cfg.main_pages)):
            pg = doc[i]
            if rotate:                                       # in memory only - the stored file is not changed
                pg.set_rotation((pg.rotation + rotate) % 360)
            r = pg.rect
            clip = pymupdf.Rect(0, r.height * y0, r.width, r.height * y1)
            z = max(cfg.image_zoom, width_px / r.width)
            out.append(base64.b64encode(_encode(pg.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=clip, alpha=False), path)).decode())
    return out


def totals_images(path: str | Path) -> list[str]:
    """Bottom half of the invoice pages at high resolution - the tax / totals box. Used for a focused second
    read when the first read of the amounts does not add up."""
    cfg = get_settings()
    out = []
    with _open(path) as doc:
        for i in range(min(doc.page_count, cfg.main_pages)):
            pg = doc[i]
            r = pg.rect
            clip = pymupdf.Rect(0, r.height * 0.45, r.width, r.height)
            z = max(cfg.image_zoom, cfg.totals_width_px / r.width)
            out.append(base64.b64encode(_encode(pg.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=clip, alpha=False), path)).decode())
    return out


def grn_stamp_images(path: str | Path) -> list[str]:
    """Bottom 55 % of the first pages - that is where the KTFL receiving stamp sits. Half the pixels of
    a full page (faster) and the higher zoom makes the handwriting clearer."""
    cfg = get_settings()
    out = []
    with _open(path) as doc:
        for i in range(min(doc.page_count, cfg.grn_pages)):
            pg = doc[i]
            r = pg.rect
            clip = pymupdf.Rect(0, r.height * 0.45, r.width, r.height)
            pix = pg.get_pixmap(matrix=pymupdf.Matrix(cfg.grn_zoom, cfg.grn_zoom), clip=clip, alpha=False)
            out.append(base64.b64encode(_encode(pix, path)).decode())
    return out


def grn_top_images(path: str | Path) -> list[str]:
    """TOP 50 % of the first page: SERVICE invoices (and many others) carry the handwritten GRN / PO in the upper right, beside the vendor
    letterhead - outside the bottom crop used for the receiving stamp."""
    cfg = get_settings()
    out = []
    with _open(path) as doc:
        if doc.page_count:
            pg = doc[0]
            r = pg.rect
            clip = pymupdf.Rect(0, 0, r.width, r.height * 0.5)
            pix = pg.get_pixmap(matrix=pymupdf.Matrix(cfg.grn_zoom, cfg.grn_zoom), clip=clip, alpha=False)
            out.append(base64.b64encode(_encode(pix, path)).decode())
    return out


def text_layer(path: str | Path, per_page: int = 2000) -> str:
    parts = []
    with _open(path) as doc:
        for i, p in enumerate(doc, 1):
            t = p.get_text("text")
            q = text_quality(t)
            if t.strip() and q is not None and q >= 0.08:          # a sideways scan's OCR text is noise - do not feed it on
                parts.append(f"--- PAGE {i} ---\n{t[:per_page]}")
    return "\n".join(parts)


def render_page_png(path: str | Path, page: int = 1, zoom: float = 1.6) -> bytes:
    """One page as PNG bytes for the dashboard's 'Digital invoice' viewer (page is 1-based)."""
    with _open(path) as doc:
        if page < 1 or page > doc.page_count:
            raise IndexError(f"page {page} out of range (1..{doc.page_count})")
        return doc[page - 1].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")


def page_size(path: str | Path, page: int) -> tuple[float, float]:
    """(width, height) in points of a page as displayed (rotation applied)."""
    with _open(path) as doc:
        r = doc[page - 1].rect
        return r.width, r.height


def render_crop_png(path: str | Path, page: int, x: float, y: float, w: float, h: float,
                    min_width: int = 1100, max_side: int = 2400) -> bytes:
    """A region of one page as PNG, for the 'Lens' scan. x, y, w, h are FRACTIONS (0..1) of the page exactly as the
    dashboard shows it (rotation applied). Small regions are enlarged so handwriting is readable."""
    x0, y0 = max(0.0, min(1.0, x)), max(0.0, min(1.0, y))
    x1, y1 = max(0.0, min(1.0, x + w)), max(0.0, min(1.0, y + h))
    if x1 - x0 < 0.003 or y1 - y0 < 0.003:
        raise ValueError("selection is too small")
    with _open(path) as doc:
        if page < 1 or page > doc.page_count:
            raise IndexError(f"page {page} out of range (1..{doc.page_count})")
        pg = doc[page - 1]
        r = pg.rect
        pad_x, pad_y = 0.01 * r.width, 0.006 * r.height
        clip = pymupdf.Rect(r.x0 + x0 * r.width - pad_x, r.y0 + y0 * r.height - pad_y,
                            r.x0 + x1 * r.width + pad_x, r.y0 + y1 * r.height + pad_y) & r
        z = min_width / max(clip.width, 1.0)
        z = max(z, 2.0)
        z = min(z, max_side / max(clip.width, clip.height))
        return pg.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=clip, alpha=False).tobytes("png")


def locate_pdf(filename: str | None, source_path: str | None = None) -> Path | None:
    """The stored path when it still exists, otherwise search the configured folders by file name
    (invoices extracted earlier by the stand-alone script only have the file name)."""
    if source_path and Path(source_path).is_file():
        return Path(source_path)
    if not filename:
        return None
    for folder in get_settings().search_dirs:
        if not folder.is_dir():
            continue
        direct = folder / filename
        if direct.is_file():
            return direct
        for hit in folder.rglob(Path(filename).name):
            if hit.is_file():
                return hit
    return None


def b64_png_from_bytes(data: bytes) -> str:
    return base64.b64encode(data).decode()


# ------------------------------------------------------------------ scanned pages that were fed in sideways
def text_quality(text: str) -> float | None:
    """Share of real words in a page's text layer. ~0.2-0.45 for a normal invoice, ~0.02 when the page was scanned
    sideways and the scanner's OCR produced gibberish. None = no text layer at all."""
    w = text.split()
    if not w:
        return None
    good = [x for x in w if re.fullmatch(r"[A-Za-z]{4,}", x) and re.search(r"[aeiouAEIOU]", x)]
    return len(good) / len(w)


def _unreadable(page) -> bool:
    q = text_quality(page.get_text())
    return q is None or q < 0.08


def fix_orientation(path: str | Path, probe) -> list[tuple[int, int]]:
    """Scanned pages whose text layer is gibberish / missing are checked by the model with a plain yes/no
    question - "is the text upright?". Upright (the usual case) -> left alone. Otherwise the page is shown turned
    90 / 270 / 180 degrees and the model is asked the same; it is turned only when EXACTLY ONE of the three is
    upright (unclear -> left as it is). Done with the PDF's own page rotation, so reading, GRN stamp and the
    dashboard viewer all see the page upright; only the stored working copy is changed.
    probe(image_b64) -> True / False / None.  Returns [(page_no, degrees)]."""
    from . import orient
    if is_image_name(str(path)) or (probe is None and not orient.available()):
        return []
    from PIL import Image
    cfg = get_settings()
    done: list[tuple[int, int]] = []
    doc = pymupdf.open(str(path))

    def b64(im) -> str:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=80)
        return base64.b64encode(buf.getvalue()).decode()

    try:
        for i in range(min(doc.page_count, max(cfg.main_pages, cfg.grn_pages))):
            pg = doc[i]
            if pg.rotation or not _unreadable(pg):
                continue
            side = max(pg.rect.width, pg.rect.height)
            pix = pg.get_pixmap(matrix=pymupdf.Matrix(1000 / side, 1000 / side), alpha=False)
            base = Image.open(io.BytesIO(pix.tobytes("jpeg", jpg_quality=80)))
            try:
                from . import orient
                if orient.available():
                    big = Image.open(io.BytesIO(pg.get_pixmap(matrix=pymupdf.Matrix(1500 / side, 1500 / side),
                                                              alpha=False).tobytes("jpeg", jpg_quality=85)))
                    deg, sure = orient.best_rotation(big)
                    if sure:
                        if deg:
                            pg.set_rotation(deg)
                            done.append((i + 1, deg))
                        continue                      # OCR was sure (upright or turned) - no need to ask the model
                if probe is None or probe(b64(base)) is not False:            # upright, or no answer -> do not touch
                    continue
                ok = [deg for deg in (90, 270, 180) if probe(b64(base.rotate(-deg, expand=True))) is True]
            except Exception as exc:
                log.warning("orientation check of page %s failed: %s", i + 1, exc)
                continue
            if len(ok) == 1:
                pg.set_rotation(ok[0])
                done.append((i + 1, ok[0]))
            else:
                log.info("%s page %s looks sideways but the direction is unclear %s - left as it is", Path(path).name,
                         i + 1, ok)
        if done:
            data = doc.tobytes()
    finally:
        doc.close()
    if done:
        Path(path).write_bytes(data)
        log.info("%s: pages turned upright %s", Path(path).name, done)
    return done
