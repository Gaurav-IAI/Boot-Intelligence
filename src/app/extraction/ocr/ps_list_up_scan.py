"""Read scanned Uttar Pradesh polling-station lists by OCR.

Many UP district lists are page scans, some printed sideways. The tables are the ones the text
lists use (see parsers/ps_list_up.py): the draft lists' ten-column Annexure-1 (with elector
counts), or the final lists' five or six columns (no counts) —

    draft: 1 station no. | 2 locality | 3 building | 4 room area | 5 doors | 6 polling area |
           7 voters (all/men/women) | 8 electors | 9 max distance | 10 remarks
    final: station no. | location | [polling-centre no.] | building | polling area | voters
           (the centre number, where printed, sits before or after the building)

Each list is read geometrically:

  * orientation from Tesseract's OSD (the list's majority decides where OSD cannot tell), then
    the skew that sharpens the horizontal projection most;
  * the ruled grid from projections: vertical rules by prominence over their neighbourhood (faint
    rules stand out where an absolute level would not); the column count most pages agree on
    (5, 6 or 10) and their median rules become the list's template, shifted onto pages where
    some rules were not found; a page the template does not fit is skipped and reported;
  * which column is which from the header captions ("भवन" = building, "क्षेत्र" = polling area,
    "परिक्षेत्र"/"स्थान" = location, "कुल संख्या" = electors), else the usual order for that count;
  * text columns are OCR'd as one strip per page, words going to the row band they sit in;
    station numbers and elector counts are read cell by cell, digits only.

OCR is evidence, not a record. Station numbers that do not fit the running sequence are dropped
(see `assign_serials`), elector counts outside 50..3000 are withheld, and every row carries its
OCR confidence. Rows stored from here are marked extraction_method="ocr" and are never shown as
Verified.
"""
from __future__ import annotations

import io
import os
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pymupdf

from ..parsers.ps_list_up import PsRow
from .engine import _tesseract_cmd, ocr_available, tesseract_config
from .ps_list_scan import assign_serials

# many Tesseract processes run side by side: one thread each is faster overall
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

PARSER_NAME = "ps_list_up_scan_ocr"
PARSER_VERSION = "1.1.0"
DPI = 300
OSD_DPI = 150
COLUMN_COUNTS = (10, 6, 5)
# the usual column of each field (0-based) when the header captions cannot be read
DEFAULT_ROLES = {
    10: dict(station=0, locality=1, building=2, area=5, electors=7),
    6: dict(station=0, locality=1, building=3, area=4, electors=None),
    5: dict(station=0, locality=1, building=2, area=3, electors=None),
}
MIN_ELECTORS, MAX_ELECTORS = 50, 3000
MIN_COLUMN_WIDTH = 80      # px at DPI: the narrowest column is wider than this
THRESHOLDS = (0.5, 0.4, 0.3, 0.25, 0.2, 0.15)
A4_LONG_SIDE = 842.0       # points
_DEV = str.maketrans("०१२३४५६७८९", "0123456789")
_DARK = 170
_CAPTION = re.compile(r"भवन|परिक्षेत्र|मतदान\s*क्षेत्र|मतदाताओं|संख्या|क्रम")
# PyMuPDF is not thread-safe: pages are loaded and rendered one at a time (cheap next to OCR)
_MUPDF = threading.Lock()


@dataclass
class ScanPage:
    page: int
    rotation: int = 0
    skew: float = 0.0
    columns: int = 0
    rows: int = 0
    skipped: str | None = None       # why the page gave no rows


@dataclass
class ScanResult:
    rows: list[PsRow] = field(default_factory=list)
    pages: list[ScanPage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    serial_coverage: float = 0.0
    columns: int = 0
    roles: dict = field(default_factory=dict)
    printed_total: int | None = None

    @property
    def pages_read(self) -> int:
        return sum(1 for p in self.pages if not p.skipped)


# --------------------------------------------------------------------------
# rendering and geometry
# --------------------------------------------------------------------------
def _png(doc: pymupdf.Document, pno: int, dpi: int) -> bytes:
    """The page rendered as if it were A4 at `dpi`: scans are stored at many page sizes (an
    A4 sheet scanned as a 1720 x 2249 pt page), and the geometry expects A4-like pixel sizes."""
    with _MUPDF:
        page = doc.load_page(pno)
        scale = A4_LONG_SIDE / max(page.rect.width, page.rect.height)
        return page.get_pixmap(dpi=max(36, round(dpi * scale))).tobytes("png")


def _groups(idx: np.ndarray, gap: int) -> list[tuple[int, int]]:
    """Runs of indices no more than `gap` apart, as (first, last)."""
    out: list[list[int]] = []
    for x in idx:
        if out and x - out[-1][1] <= gap:
            out[-1][1] = int(x)
        else:
            out.append([int(x), int(x)])
    return [(a, b) for a, b in out]


def rule_positions(dark: np.ndarray, min_share: float, gap: int = 6) -> list[int]:
    """Centres of horizontal ruled lines: rows whose dark share reaches `min_share`."""
    prof = np.convolve(dark.mean(axis=1), np.ones(3) / 3, mode="same")
    return [(a + b) // 2 for a, b in _groups(np.where(prof >= min_share)[0], gap)]


def skew_angle(gray: np.ndarray, limit: float = 2.0, step: float = 0.1, factor: int = 4) -> float:
    """The small rotation (degrees) that makes the horizontal rules sharpest."""
    from PIL import Image
    small = Image.fromarray(gray).resize((gray.shape[1] // factor, gray.shape[0] // factor))
    best, best_score = 0.0, -1.0
    for a in np.arange(-limit, limit + step / 2, step):
        rot = np.asarray(small.rotate(float(a), fillcolor=255)) < _DARK
        score = float((rot.mean(axis=1) ** 2).sum())
        if score > best_score:
            best, best_score = float(a), score
    return round(best, 2)


def osd_rotation(img) -> int | None:
    """Clockwise degrees to turn the page upright (0, 90, 180, 270) from Tesseract OSD; None
    when OSD cannot tell (the list's other pages then decide)."""
    import pytesseract
    try:
        osd = pytesseract.image_to_osd(img, config=(tesseract_config() + " --psm 0").strip())
    except Exception:
        return None
    m = re.search(r"Rotate:\s*(\d+)", osd)
    conf = re.search(r"Orientation confidence:\s*([\d.]+)", osd)
    if not m or (conf and float(conf.group(1)) < 1.0):
        return None
    return int(m.group(1)) % 360


@dataclass
class PageGeom:
    rotation: int | None
    skew: float
    rows: list[int]                 # horizontal rule ys (DPI coordinates)
    profile: np.ndarray | None      # dark share per x between the first and last rule


def render(doc: pymupdf.Document, pno: int, rotation: int,
           skew: float | None = None) -> tuple[np.ndarray, float]:
    """Page `pno` as a grayscale array at DPI, turned upright and deskewed."""
    from PIL import Image
    img = Image.open(io.BytesIO(_png(doc, pno, DPI))).convert("L")
    if rotation:
        img = img.rotate(-rotation, expand=True, fillcolor=255)     # PIL turns counter-clockwise
    if skew is None:
        skew = skew_angle(np.asarray(img))
    if skew:
        img = img.rotate(skew, fillcolor=255, resample=Image.BICUBIC)
    return np.asarray(img), skew


def page_rotation(doc: pymupdf.Document, pno: int) -> int | None:
    from PIL import Image
    return osd_rotation(Image.open(io.BytesIO(_png(doc, pno, OSD_DPI))))


def geometry(doc: pymupdf.Document, pno: int, rotation: int) -> PageGeom:
    """Skew and rules measured on a low-resolution render, in DPI coordinates."""
    from PIL import Image
    img = Image.open(io.BytesIO(_png(doc, pno, OSD_DPI))).convert("L")
    if rotation:
        img = img.rotate(-rotation, expand=True, fillcolor=255)
    skew = skew_angle(np.asarray(img), factor=2)
    if skew:
        img = img.rotate(skew, fillcolor=255, resample=Image.BICUBIC)
    dark = np.asarray(img) < _DARK
    k = DPI // OSD_DPI
    ys = [y * k for y in rule_positions(dark, min_share=0.35, gap=3)]
    profile = None
    if len(ys) >= 3:
        prof = dark[ys[0] // k:ys[-1] // k].mean(axis=0)
        profile = np.repeat(np.convolve(prof, np.ones(3) / 3, mode="same"), k)
    return PageGeom(rotation, skew, ys, profile)


def prominence(profile: np.ndarray, window: int = 61) -> np.ndarray:
    """How far each x stands above its neighbourhood: a ruled line is a narrow peak, a column of
    text a broad plateau."""
    from numpy.lib.stride_tricks import sliding_window_view
    pad = window // 2
    padded = np.pad(profile, pad, mode="edge")
    return profile - np.median(sliding_window_view(padded, window), axis=1)


def peaks(profile: np.ndarray, threshold: float) -> list[int]:
    return [(a + b) // 2 for a, b in _groups(np.where(prominence(profile) >= threshold)[0], 6)]


def clean_rules(profile: np.ndarray, counts=COLUMN_COUNTS) -> list[int] | None:
    """The page's column rules when some prominence level finds exactly the rules of one of the
    known tables (5, 6 or 10 columns), every column at least MIN_COLUMN_WIDTH wide."""
    for t in THRESHOLDS:
        xs = peaks(profile, t)
        if len(xs) - 1 in counts and min(b - a for a, b in zip(xs, xs[1:])) >= MIN_COLUMN_WIDTH:
            return xs
    return None


def fit_template(profile: np.ndarray, template: list[int], tol: int = 25) -> list[int] | None:
    """The list's column template shifted onto this page's rules (scans shift a little between
    pages); None unless more than half of its rules are found on the page."""
    found = peaks(profile, min(THRESHOLDS))
    best, best_shift = 0, 0
    for f in found:
        for t in template:
            shift = f - t
            score = sum(1 for tt in template if any(abs(tt + shift - x) <= tol for x in found))
            if score > best:
                best, best_shift = score, shift
    if best * 2 <= len(template):
        return None
    out = []
    for t in template:
        near = [x for x in found if abs(t + best_shift - x) <= tol]
        out.append(min(near, key=lambda x: abs(t + best_shift - x)) if near else t + best_shift)
    return out


def column_template(geoms: list[PageGeom]) -> list[int] | None:
    """The rules the list's clean pages agree on: the column count most of them show, then the
    median of those pages' rules, each page aligned on its first rule."""
    clean = [xs for g in geoms if g.profile is not None and (xs := clean_rules(g.profile))]
    if not clean:
        return None
    n = Counter(len(xs) for xs in clean).most_common(1)[0][0]
    clean = [xs for xs in clean if len(xs) == n]
    base = int(np.median([xs[0] for xs in clean]))
    offsets = np.median([[x - xs[0] for x in xs] for xs in clean], axis=0)
    return [base + int(o) for o in offsets]


def columns_of(xs: list[int]) -> list[tuple[int, int]]:
    return list(zip(xs, xs[1:]))


# --------------------------------------------------------------------------
# OCR
# --------------------------------------------------------------------------
def _cell(gray: np.ndarray, box: tuple[int, int, int, int]) -> np.ndarray:
    """A cell's pixels inside its rules, with any rule remnants whitened."""
    y0, y1, x0, x1 = box
    cell = gray[y0 + 4:y1 - 3, x0 + 5:x1 - 4].copy()
    if cell.size:
        dark = cell < _DARK
        cell[dark.mean(axis=1) > 0.5, :] = 255
        cell[:, dark.mean(axis=0) > 0.5] = 255
    return cell


def _blank(cell: np.ndarray) -> bool:
    return cell.size == 0 or (cell < _DARK).mean() < 0.002


def _digits(cell: np.ndarray) -> str:
    """A number cell read on its own, digits only (one line; failing that, a block)."""
    import pytesseract
    from PIL import Image
    if _blank(cell):
        return ""
    img = Image.fromarray(np.pad(cell, 20, constant_values=255))
    for psm in (7, 6):
        cfg = (tesseract_config() + f" --psm {psm} -c tessedit_char_whitelist=0123456789").strip()
        text = " ".join(pytesseract.image_to_string(img, lang="eng", config=cfg).split())
        if text:
            return text
    return ""


def _text(cell: np.ndarray) -> str:
    """A text cell (Hindi), plain."""
    import pytesseract
    from PIL import Image
    if _blank(cell):
        return ""
    img = Image.fromarray(np.pad(cell, 20, constant_values=255))
    return " ".join(pytesseract.image_to_string(img, lang="hin", config=(tesseract_config() + " --psm 6").strip()).split())


def read_number(text: str) -> int | None:
    digits = re.sub(r"\D", "", (text or "").translate(_DEV))
    return int(digits) if digits and len(digits) <= 4 else None


def _strip_words(gray: np.ndarray, col: tuple[int, int], y0: int, y1: int) -> list[tuple[str, int, float]]:
    """One text column OCR'd as a single image: (word, y centre on the page, confidence).
    Horizontal rules inside the strip are whitened so they are not read."""
    import pytesseract
    from PIL import Image
    strip = gray[y0:y1, col[0] + 5:col[1] - 4].copy()
    if strip.size == 0:
        return []
    dark = strip < _DARK
    strip[np.convolve(dark.mean(axis=1), np.ones(3) / 3, mode="same") > 0.45, :] = 255
    strip[:, dark.mean(axis=0) > 0.5] = 255
    data = pytesseract.image_to_data(Image.fromarray(np.pad(strip, ((0, 0), (20, 20)), constant_values=255)),
                                     lang="hin", config=(tesseract_config() + " --psm 6").strip(),
                                     output_type=pytesseract.Output.DICT)
    out = []
    for t, top, h, c in zip(data["text"], data["top"], data["height"], data["conf"]):
        t = t.strip()
        if t and float(c) >= 0:
            out.append((t, y0 + top + h // 2, float(c)))
    return out


def _in_band(words, y0: int, y1: int) -> tuple[str, list[float]]:
    hits = [w for w in words if y0 < w[1] < y1]
    return " ".join(w[0] for w in hits), [w[2] for w in hits]


def roles_from_captions(captions: list[str]) -> dict[str, int | None] | None:
    """Which column is which, from the header captions OCR'd per column; None unless the
    building column is recognised (the one caption every table carries)."""
    roles: dict[str, int | None] = {"station": 0, "locality": None, "building": None, "area": None,
                                    "electors": None}
    for k, t in enumerate(captions):
        t = t.replace(" ", "")
        if k == 0:
            continue
        if "भवन" in t and roles["building"] is None:
            roles["building"] = k
        elif "कुल" in t and "संख्या" in t and roles["electors"] is None:
            roles["electors"] = k
        elif ("परिक्षेत्र" in t or "स्थान" in t or "स्थिति" in t) and roles["locality"] is None:
            roles["locality"] = k
        elif "क्षेत्र" in t and "फल" not in t and roles["area"] is None:     # not क्षेत्रफल (room area)
            roles["area"] = k
    return roles if roles["building"] is not None else None


def header_captions(gray: np.ndarray, ys: list[int], xs: list[int]) -> list[str]:
    """Each column's text in the header: the bands above the first row whose station cell reads
    as a number."""
    cols = columns_of(xs)
    bands = [(a, b) for a, b in zip(ys, ys[1:]) if b - a >= 40]
    head_bottom = None
    for y0, y1 in bands[:6]:
        if read_number(_digits(_cell(gray, (y0, y1, cols[0][0], cols[0][1])))) not in (None, 1, 2, 3):
            break
        cap = _text(_cell(gray, (y0, y1, cols[0][0], cols[0][1])))
        if cap and not re.fullmatch(r"[\d\s]*", cap.translate(_DEV)):
            head_bottom = y1
    if head_bottom is None:
        head_bottom = bands[0][1] if bands else ys[0]
    return [_text(_cell(gray, (ys[0], head_bottom, a, b))) for a, b in cols]


def read_page(gray: np.ndarray, ys: list[int], xs: list[int], roles: dict, pno: int, pool=None) -> list[dict]:
    """Every row of one page, in order."""
    cols = columns_of(xs)
    bands = [(a, b) for a, b in zip(ys, ys[1:]) if b - a >= 40]
    if not bands:
        return []
    top, bottom = bands[0][0], bands[-1][1]
    text_roles = [r for r in ("building", "locality", "area") if roles.get(r) is not None]
    run = pool.map if pool is not None else map
    strips = dict(zip(text_roles, run(lambda r: _strip_words(gray, cols[roles[r]], top, bottom), text_roles)))
    # numbers decide what is kept, so each is read from its own cell (more reliable than a strip)
    num_roles = [r for r in ("station", "electors") if roles.get(r) is not None]
    jobs = [(b, r) for b in bands for r in num_roles]
    digits = dict(zip(jobs, run(lambda j: _digits(_cell(gray, (j[0][0], j[0][1], *cols[roles[j[1]]]))), jobs)))
    rows = []
    for y0, y1 in bands:
        station_raw = digits[((y0, y1), "station")]
        station = read_number(station_raw)
        building, c_building = _in_band(strips.get("building", []), y0, y1)
        if station is None and (not building or _CAPTION.search(building)):
            continue                       # caption, column-number row or an empty band
        if station is not None and building and re.fullmatch(r"[\d\s]*", building.translate(_DEV)):
            continue                       # the "1 2 3 ..." column-number row
        electors = read_number(digits[((y0, y1), "electors")]) if "electors" in num_roles else None
        locality, c_locality = _in_band(strips.get("locality", []), y0, y1)
        area, c_area = _in_band(strips.get("area", []), y0, y1)
        conf = c_building + c_locality + c_area
        rows.append(dict(
            page=pno, band=(y0, y1), station=station, station_raw=station_raw,
            locality=locality, building=building, area=area,
            electors=electors if electors is not None and MIN_ELECTORS <= electors <= MAX_ELECTORS else None,
            confidence=round(sum(conf) / len(conf) / 100, 3) if conf else 0.0))
    return rows


def read_scanned_up_list(path: Path, ac_number: int | None = None, *, workers: int = 14,
                         max_pages: int | None = None) -> ScanResult:
    """OCR one scanned UP polling-station list into rows (station number, location, building,
    polling area, electors where printed), dropping numbers that do not fit the sequence."""
    ok, reason = ocr_available()
    if not ok:
        raise RuntimeError(reason)
    import pytesseract
    pytesseract.pytesseract.tesseract_cmd = _tesseract_cmd()
    res = ScanResult()
    raw: list[dict] = []
    with pymupdf.open(path) as doc:
        n = doc.page_count if max_pages is None else min(max_pages, doc.page_count)
        # Tesseract runs as a subprocess, so threads parallelise it. Pass 1: orientation (the
        # list's majority where OSD cannot tell), skew and rules of every page.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rots = list(pool.map(lambda p: page_rotation(doc, p), range(n)))
            known = [r for r in rots if r is not None]
            usual = max(set(known), key=known.count) if known else 0
            rots = [usual if r is None else r for r in rots]
            geoms = list(pool.map(lambda p: geometry(doc, p, rots[p]), range(n)))
        template = column_template(geoms)
        res.columns = len(template) - 1 if template else 0
        plans = []
        for p, g in enumerate(geoms):
            info = ScanPage(page=p + 1, rotation=g.rotation or 0, skew=g.skew)
            res.pages.append(info)
            if g.profile is None or template is None:
                info.skipped = "no table found"
                continue
            xs = clean_rules(g.profile, counts=(res.columns,)) or fit_template(g.profile, template)
            if xs is None:
                info.skipped = "table columns not found"
                continue
            info.columns = len(xs) - 1
            plans.append((p, g, xs, info))
        if not plans:
            res.warnings.append("no page with a readable table grid")
            return res

        # which column is which: the first page's header, else the usual order for the count
        p, g, xs, _ = plans[0]
        gray, _ = render(doc, p, g.rotation or 0, g.skew)
        roles = roles_from_captions(header_captions(gray, g.rows, xs))
        if roles is None:
            roles = dict(DEFAULT_ROLES[res.columns])
            res.warnings.append(f"header captions not read; the usual {res.columns}-column order assumed")
        res.roles = roles

        # Pass 2: the cells. A few pages are rendered at a time; their rows share one pool, so the
        # Tesseract processes stay busy whatever the rows per page.
        with ThreadPoolExecutor(max_workers=workers) as cells, ThreadPoolExecutor(max_workers=3) as pages:
            def ocr(plan):
                p, g, xs, info = plan
                gray, _ = render(doc, p, g.rotation or 0, g.skew)
                rows = read_page(gray, g.rows, xs, roles, p + 1, pool=cells)
                info.rows = len(rows)
                return rows
            for rows in pages.map(ocr, plans):
                raw += rows
    skipped = [p for p in res.pages if p.skipped]
    if skipped:
        res.warnings.append(f"{len(skipped)} of {len(res.pages)} page(s) not read: "
                            + "; ".join(f"p{p.page} {p.skipped}" for p in skipped[:5]))
    serials = assign_serials([r["station"] for r in raw])
    by_number: dict[int, PsRow] = {}
    dropped = 0
    for r, s in zip(raw, serials):
        if s is None:
            dropped += 1
            continue
        row = PsRow(number=s, locality=r["locality"] or None, building=r["building"] or None,
                    area=r["area"] or None, electors=r["electors"], remarks=None,
                    confidence=r["confidence"], page=r["page"])
        if s in by_number:            # a station printed twice (an edit pasted over a row)
            if by_number[s].electors != row.electors:
                by_number[s].electors = None
            continue
        by_number[s] = row
    if dropped:
        res.warnings.append(f"{dropped} row(s) whose station number did not fit the sequence were dropped")
    res.rows = [by_number[k] for k in sorted(by_number)]
    if res.rows:
        lo, hi = res.rows[0].number, res.rows[-1].number
        res.serial_coverage = len(res.rows) / (hi - lo + 1)
    return res
