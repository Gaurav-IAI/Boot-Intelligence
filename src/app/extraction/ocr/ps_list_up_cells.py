"""Read scanned UP polling-station lists cell by cell (free: OpenCV + Tesseract).

`ps_list_up_scan` needs straight rules down the whole page. Phone and photocopier scans bend and
fade them, so here every table cell is found on its own: short pieces of horizontal and vertical
line are joined into a grid, and each enclosed white area is a cell. Cells with the same x-centre
form a column; the first column holds the station number.

A list numbers its stations one after another, so the numbers are read as a sequence: the readings
that agree with the row order are the anchors, and a row between two anchors that agree on the
count has its number from its place (`fill_numbers`). Readings that fit no sequence are ignored,
never stored. At least half of the stored rows must be anchors.

Everything read here is extraction_method="ocr": review required, never verified.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pymupdf

from ...config import settings
from ..parsers.ps_list_up import PsRow
from . import ps_list_up_scan as scan
from .engine import _tesseract_cmd, ocr_available, tesseract_config

PARSER_NAME = "ps_list_up_cells"
PARSER_VERSION = "1.2.0"     # 1.1.0: station column found by its sequence; rows without a closed cell
MIN_ANCHOR_SHARE = 0.5


def opencv_available() -> bool:
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False
    return True


def page_gray(doc: pymupdf.Document, pno: int, rotation: int) -> np.ndarray:
    from PIL import Image
    img = Image.open(io.BytesIO(scan._png(doc, pno, scan.DPI))).convert("L")
    if rotation:
        img = img.rotate(-rotation, expand=True, fillcolor=255)
    skew = scan.skew_angle(np.asarray(img), limit=4.0)
    if skew:
        img = img.rotate(skew, fillcolor=255, resample=Image.BICUBIC)
    return np.asarray(img)


def find_cells(gray: np.ndarray) -> list[tuple[int, int, int, int]]:
    """(x, y, width, height) of every enclosed table cell."""
    import cv2
    ink = cv2.adaptiveThreshold(cv2.GaussianBlur(gray, (3, 3), 0), 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                cv2.THRESH_BINARY_INV, 41, 9)
    k = lambda w, h: cv2.getStructuringElement(cv2.MORPH_RECT, (w, h))
    # a line is thickened across itself first, so a slanted or wobbly one survives a long opening
    rows = cv2.morphologyEx(cv2.dilate(ink, k(1, 3)), cv2.MORPH_OPEN, k(70, 1))
    rows = cv2.morphologyEx(rows, cv2.MORPH_CLOSE, k(45, 3))
    cols = cv2.morphologyEx(cv2.dilate(ink, k(3, 1)), cv2.MORPH_OPEN, k(1, 45))
    cols = cv2.morphologyEx(cols, cv2.MORPH_CLOSE, k(3, 45))
    grid = cv2.dilate(cv2.bitwise_or(rows, cols), k(3, 3))
    _, _, stats, _ = cv2.connectedComponentsWithStats(cv2.bitwise_not(grid), connectivity=4)
    h, w = gray.shape
    return [(int(x), int(y), int(cw), int(ch)) for x, y, cw, ch, area in stats[1:]
            if 28 <= cw <= 0.75 * w and 28 <= ch <= 0.3 * h and area > 0.6 * cw * ch
            and x > 2 and y > 2 and x + cw < w - 2 and y + ch < h - 2]


def find_columns(cells: list[tuple[int, int, int, int]]) -> list[list[tuple[int, int, int, int]]]:
    """Cells grouped by x-centre, left to right; only groups covering at least half the height the
    fullest one covers (a column split into many small cells is not more of a column)."""
    groups: list[dict] = []
    for c in sorted(cells, key=lambda c: c[0] + c[2] / 2):
        x = c[0] + c[2] / 2
        if groups and x - groups[-1]["x"] < max(35, 0.35 * min(c[2], groups[-1]["w"])):
            g = groups[-1]
            g["cells"].append(c)
            g["x"] = float(np.median([z[0] + z[2] / 2 for z in g["cells"]]))
            g["w"] = float(np.median([z[2] for z in g["cells"]]))
        else:
            groups.append(dict(x=x, w=c[2], cells=[c]))
    covered = lambda g: sum(c[3] for c in g["cells"])
    tallest = max(map(covered, groups), default=0)
    return [sorted(g["cells"], key=lambda c: c[1]) for g in groups
            if len(g["cells"]) >= 4 and covered(g) >= 0.5 * tallest]


def fill_numbers(read: list[int | None]) -> list[tuple[int | None, bool]]:
    """(station number, read from the page) per row. Anchors are the chain of readings, rising with
    the rows, that keeps the same distance from the row order as far as possible; rows between two
    anchors that agree on the count are numbered by their place, as are rows before the first
    anchor (down to 1) and after the last."""
    idx = [i for i, n in enumerate(read) if n is not None and n > 0]
    if not idx:
        return [(None, False)] * len(read)
    score, back = {}, {}
    for a, i in enumerate(idx):
        score[i], back[i] = 1.0, None
        for j in idx[max(0, a - 60):a]:
            ds, dj = read[i] - read[j], i - j
            if ds <= 0 or ds > dj + 40:
                continue
            s = score[j] + (1.0 if ds == dj else -1.5)
            if s > score[i]:
                score[i], back[i] = s, j
    i = max(idx, key=lambda i: score[i])
    chain = []
    while i is not None:
        chain.append(i)
        i = back[i]
    chain.reverse()
    out: list[tuple[int | None, bool]] = [(None, False)] * len(read)
    for i in chain:
        out[i] = (read[i], True)
    for a, b in zip(chain, chain[1:]):
        if read[b] - read[a] == b - a:
            for i in range(a + 1, b):
                out[i] = (read[a] + i - a, False)
    for i in range(chain[0] - 1, -1, -1):
        n = read[chain[0]] - (chain[0] - i)
        if n < 1:
            break
        out[i] = (n, False)
    for i in range(chain[-1] + 1, len(read)):
        out[i] = (read[chain[-1]] + i - chain[-1], False)
    return out


def _crop(gray: np.ndarray, c: tuple[int, int, int, int], pad: int = 4) -> np.ndarray:
    x, y, w, h = c
    return gray[y + pad:y + h - pad, x + pad:x + w - pad]


def _column_text(gray: np.ndarray, cells: list[tuple[int, int, int, int] | None]) -> list[tuple[str, list[float]]]:
    """Hindi text of a column's cells, OCR'd together as one stacked image."""
    import pytesseract
    from PIL import Image
    out: list[tuple[str, list[float]]] = [("", []) for _ in cells]
    parts, spans, y = [], [], 12
    width = max((c[2] for c in cells if c), default=0) + 40
    for i, c in enumerate(cells):
        if c is None:
            continue
        crop = _crop(gray, c)
        if crop.size == 0 or (crop < scan._DARK).mean() < 0.002:
            continue
        block = np.full((crop.shape[0] + 24, width), 255, np.uint8)
        block[12:12 + crop.shape[0], 20:20 + crop.shape[1]] = crop
        parts.append(block)
        spans.append((i, y, y + block.shape[0]))
        y += block.shape[0]
    if not parts:
        return out
    img = np.vstack([np.full((12, width), 255, np.uint8), *parts])
    data = pytesseract.image_to_data(Image.fromarray(img), lang="hin", output_type=pytesseract.Output.DICT,
                                     config=(tesseract_config() + " --psm 6").strip())
    for t, top, h, conf in zip(data["text"], data["top"], data["height"], data["conf"]):
        if not t.strip() or float(conf) < 0:
            continue
        mid = top + h / 2
        i = next((i for i, a, b in spans if a <= mid < b), None)
        if i is not None:
            out[i] = ((out[i][0] + " " + t.strip()).strip(), out[i][1] + [float(conf)])
    return out


def _beside(cells: list, station: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """The column's cells on the station's line: all of those inside it (several areas), else the
    merged cell that covers it."""
    inside = [c for c in cells if station[1] - 4 <= c[1] + c[3] / 2 <= station[1] + station[3] + 4]
    if inside:
        return inside
    mid = station[1] + station[3] / 2
    return [c for c in cells if c[1] - 6 <= mid <= c[1] + c[3] + 6][:1]


def _role_text(gray: np.ndarray, col: list, stations: list) -> list[tuple[str, list[float]]]:
    owned = [_beside(col, s) for s in stations]
    flat = [c for cs in owned for c in cs]
    read = iter(_column_text(gray, flat))
    out = []
    for cs in owned:
        got = [next(read) for _ in cs]
        out.append((" ".join(t for t, _ in got if t), [c for _, cc in got for c in cc]))
    return out


def complete_rows(stations: list, partner: list) -> list[tuple[int, int, int, int]]:
    """The station cells, plus one for every partner cell (the building's) that has no station cell
    on its line: the station's box is open or faint there, but the row is."""
    if not stations:
        return []
    x = int(np.median([c[0] for c in stations]))
    w = int(np.median([c[2] for c in stations]))
    have = [c for c in stations if 0.6 * w <= c[2] <= 1.6 * w]
    added = [(x, c[1], w, c[3]) for c in partner
             if not any(s[1] - 8 <= c[1] + c[3] / 2 <= s[1] + s[3] + 8 or
                        c[1] - 8 <= s[1] + s[3] / 2 <= c[1] + c[3] + 8 for s in have)]
    return sorted(have + added, key=lambda c: c[1])


def sequence_score(read: list[int | None]) -> int:
    """How many of the readings count on, one per row (a column that restarts at 1 again and again,
    such as the areas of each station, scores low)."""
    got = [(i, n) for i, n in enumerate(read) if n]
    runs = sum(1 for (i, a), (j, b) in zip(got, got[1:]) if b - a == j - i and j - i <= 3)
    restarts = sum(1 for (_, a), (_, b) in zip(got, got[1:]) if b < a)
    return runs - 2 * restarts


def guess_roles(widths: list[float], station: int) -> dict[str, int | None]:
    """Columns by shape when the captions cannot be read: the building is the widest column after
    the station number (the last column, "for all voters", aside), the area the one after it."""
    last = len(widths) - 1
    after = [k for k in range(station + 1, max(last, station + 2)) if k <= last]
    building = max(after[:-1] or after, key=lambda k: widths[k]) if after else None
    if building is None:
        return dict(station=station, locality=None, building=None, area=None, electors=None)
    return dict(station=station, locality=building - 1 if building - 1 > station else None, building=building,
                area=building + 1 if building + 1 <= last else None, electors=None)


def _number_rows(raw: list[dict]) -> tuple[dict[int, PsRow], int, float]:
    """(station rows by number, how many numbers were read, how good the numbering is)."""
    raw = [r for r in raw if not (scan._CAPTION.search(r["building"]) and r["read"] is None)
           and not re.fullmatch(r"[\d\s]+", r["building"].translate(scan._DEV))]
    rows: dict[int, PsRow] = {}
    anchors = 0
    for r, (number, was_read) in zip(raw, fill_numbers([r["read"] for r in raw])):
        if number is None or number in rows or not (r["building"] or r["locality"]):
            continue
        anchors += was_read
        rows[number] = PsRow(number=number, locality=r["locality"] or None, building=r["building"] or None,
                             area=r["area"] or None, electors=r["electors"],
                             remarks=None if was_read else "number from its place in the list",
                             confidence=r["confidence"], page=r["page"])
    if not rows:
        return rows, 0, 0.0
    span = max(rows) - min(rows) + 1
    good = anchors >= MIN_ANCHOR_SHARE * len(rows)
    return rows, anchors, (len(rows) / span + anchors / len(rows)) * (len(rows) / max(len(raw), 1)) + good


def read_cells_list(path: Path, ac_number: int | None = None, *, workers: int = 14) -> scan.ScanResult:
    """OCR one scanned list into station rows."""
    ok, reason = ocr_available()
    if not ok:
        raise RuntimeError(reason)
    if not opencv_available():
        raise RuntimeError("OpenCV (opencv-python) is not installed")
    import cv2
    import pytesseract
    cv2.setNumThreads(2)
    pytesseract.pytesseract.tesseract_cmd = _tesseract_cmd()
    res = scan.ScanResult()
    with pymupdf.open(path) as doc, ThreadPoolExecutor(workers) as pool:
        n = doc.page_count
        rots = list(pool.map(lambda p: scan.page_rotation(doc, p), range(n)))
        known = [r for r in rots if r is not None]
        rotation = max(set(known), key=known.count) if known else 0

        def layout(p: int):
            return find_columns(find_cells(page_gray(doc, p, rotation)))
        with ThreadPoolExecutor(3) as few:            # each page is a 9-megapixel picture
            pages = list(few.map(layout, range(n)))
        counts = Counter(len(c) for c in pages if len(c) >= 3)
        if not counts:
            res.warnings.append("no page with a readable table")
            return res
        usual = counts.most_common(1)[0][0]
        res.columns = usual
        full = [p for p, c in enumerate(pages) if len(c) == usual]
        # each column's place across the table, from the pages that show all of them
        place = np.median([[(np.median([c[0] + c[2] / 2 for c in col]) - cols[0][0][0])
                            / max(cols[-1][0][0] + cols[-1][0][2] - cols[0][0][0], 1) for col in cols]
                           for cols in (pages[p] for p in full)], axis=0)

        # the station column is the one whose numbers follow one another (some lists put a tehsil,
        # serial or polling-centre column before it)
        tried = sorted({full[len(full) * q // 4] for q in (1, 2, 3)})
        scores = []
        for p in tried:
            gray = page_gray(doc, p, rotation)
            scores.append([sequence_score([scan.read_number(t) for t in pool.map(
                lambda c: scan._digits(_crop(gray, c)), pages[p][k])]) for k in range(min(4, usual - 1))])
        total = np.sum(scores, axis=0)
        station = int(np.argmax(total)) if max(total) >= 4 and max(total) > 1.3 * max(total[0], 0) else 0
        gray = page_gray(doc, full[0], rotation)
        captions = [" ".join(scan._text(_crop(gray, c)) for c in col[:2]) for col in pages[full[0]]]
        roles = scan.roles_from_captions(captions)
        widths = [float(np.median([c[2] for c in col])) for col in pages[full[len(full) // 2]]]
        # "मतदान क्षेत्र" heads the area, which follows the building: before it, it is the locality
        if roles and roles["area"] is not None and roles["building"] is not None and roles["area"] < roles["building"]:
            roles["locality"], roles["area"] = roles["area"], roles["building"] + 1
        if roles is None or roles["building"] is None or roles["building"] <= station:
            roles = (dict(scan.DEFAULT_ROLES[10]) if usual == 10 and station == 0 else guess_roles(widths, station))
            res.warnings.append(f"header captions not read; columns taken from their shape ({usual} columns)")
        roles["station"] = station
        for r in ("locality", "area", "electors"):
            if roles.get(r) is not None and (roles[r] >= usual or roles[r] == station):
                roles[r] = None
        res.roles = roles
        partner = roles["building"] if roles.get("building") is not None else min(station + 1, usual - 1)

        raw: list[dict] = []
        for p, cols in enumerate(pages):
            info = scan.ScanPage(page=p + 1, rotation=rotation, columns=len(cols))
            res.pages.append(info)
            if len(cols) < 2:
                info.skipped = "table not found"
                continue
            if len(cols) == usual:
                by_place = list(cols)
            else:                                     # some columns lost: placed by where they stand
                x0 = cols[0][0][0]
                span = max(cols[-1][0][0] + cols[-1][0][2] - x0, 1)
                by_place = [[] for _ in range(usual)]
                for col in cols:
                    at = (np.median([c[0] + c[2] / 2 for c in col]) - x0) / span
                    by_place[int(np.argmin(np.abs(place - at)))] = col
            real = set(by_place[station])
            stations = complete_rows(by_place[station], by_place[partner] if partner != station else [])
            if not stations:
                info.skipped = "station column not found"
                continue
            gray = page_gray(doc, p, rotation)
            numbers = list(pool.map(lambda c: scan._digits(_crop(gray, c)), stations))
            text = {}
            for role in ("building", "locality", "area"):
                k = roles.get(role)
                text[role] = (_role_text(gray, by_place[k], stations)
                              if k is not None and k < usual else [("", [])] * len(stations))
            k = roles.get("electors")
            electors = (list(pool.map(lambda s: scan._digits(_crop(gray, c[0])) if (c := _beside(by_place[k], s)) else "",
                                      stations)) if k is not None and k < usual else [""] * len(stations))
            for i in range(len(stations)):
                conf = [c for r in text.values() for c in r[i][1]]
                e = scan.read_number(electors[i])
                raw.append(dict(page=p + 1, real=stations[i] in real, read=scan.read_number(numbers[i]), electors=e
                                if e is not None and scan.MIN_ELECTORS <= e <= scan.MAX_ELECTORS else None,
                                confidence=round(sum(conf) / len(conf) / 100, 3) if conf else 0.0,
                                **{r: text[r][i][0] for r in text}))
            info.rows = len(stations)
    # with and without the rows whose station box was not closed: whichever gives the fuller list
    best = max((_number_rows(raw), _number_rows([r for r in raw if r["real"]])), key=lambda x: x[2])
    rows, anchors, _ = best
    res.rows = [rows[k] for k in sorted(rows)]
    if res.rows:
        res.serial_coverage = len(res.rows) / (res.rows[-1].number - res.rows[0].number + 1)
        res.warnings.append(f"{anchors} station numbers read, {len(res.rows) - anchors} from their place in the list")
        if anchors < MIN_ANCHOR_SHARE * len(res.rows):
            res.warnings.append("too few station numbers read: list refused")
            res.rows, res.serial_coverage = [], 0.0
    return res


def cache_file(path: Path) -> Path:
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()[:24]
    return settings.processed_dir / "ocr" / "up_cells" / f"{digest}_{PARSER_VERSION}.json"


def read_cells_cached(path: Path, ac_number: int | None = None, *, workers: int = 14) -> scan.ScanResult:
    """`read_cells_list`, kept on disk by the PDF's content: a list is OCR'd once per version."""
    at = cache_file(path)
    if at.exists():
        d = json.loads(at.read_text(encoding="utf-8"))
        return scan.ScanResult(rows=[PsRow(**r) for r in d["rows"]], warnings=d["warnings"],
                               serial_coverage=d["serial_coverage"], columns=d["columns"], roles=d["roles"])
    res = read_cells_list(path, ac_number, workers=workers)
    at.parent.mkdir(parents=True, exist_ok=True)
    tmp = at.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(rows=[asdict(r) for r in res.rows], warnings=res.warnings, columns=res.columns,
                                   serial_coverage=res.serial_coverage, roles=res.roles), ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(at)
    return res
