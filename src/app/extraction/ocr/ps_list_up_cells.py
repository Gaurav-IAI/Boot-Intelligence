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
from itertools import combinations
from pathlib import Path

import numpy as np
import pymupdf

from ...config import settings
from ..parsers.ps_list_up import PsRow
from . import digit_shapes
from . import ps_list_up_scan as scan
from .engine import _tesseract_cmd, ocr_available, tesseract_config

PARSER_NAME = "ps_list_up_cells"
PARSER_VERSION = "1.7.1"     # 1.3.0: digit shapes learnt from the list; 1.7.0: building and area columns checked by their words; gaps re-read against the missing numbers; digit bank for faint lists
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
    skew = scan.skew_angle(np.asarray(img), limit=7.0)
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
    grid[:3], grid[-3:], grid[:, :3], grid[:, -3:] = 255, 255, 255, 255     # boxes cut by the page's edge
    _, _, stats, _ = cv2.connectedComponentsWithStats(cv2.bitwise_not(grid), connectivity=4)
    h, w = gray.shape
    return [(int(x), int(y), int(cw), int(ch)) for x, y, cw, ch, area in stats[1:]
            if 28 <= cw <= 0.75 * w and 28 <= ch <= 0.3 * h and area > 0.6 * cw * ch
            and y > 3 and y + ch < h - 3]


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


def complete_rows(stations: list, partner: list, where: tuple[int, int] | None = None) -> list[tuple[int, int, int, int]]:
    """The station cells, plus one for every partner cell (the building's) that has no station cell
    on its line: the station's box is open or faint there, but the row is."""
    if not stations:
        # the whole station column was lost on this page: where it should be
        if where is None or where[1] < 28 or where[0] + where[1] < 28:
            return []
        x = max(where[0], 0)
        return [(x, c[1], where[0] + where[1] - x, c[3]) for c in partner]
    w = int(np.median([c[2] for c in stations]))
    have = [c for c in stations if 0.6 * w <= c[2] <= 1.6 * w] or stations
    # on a tilted page the column moves across as it goes down: the distance to the partner's box stays
    beside = [c[0] - q[0] for c in have for q in partner if abs(q[1] + q[3] / 2 - c[1] - c[3] / 2) < max(c[3], q[3]) / 2]
    offset = int(np.median(beside)) if len(beside) >= 3 else None
    x = int(np.median([c[0] for c in have]))
    added = [(max(c[0] + offset, 0) if offset is not None else x, c[1], w, c[3]) for c in partner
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


_BUILDING = re.compile(r"विद्यालय|वि[0०.]|प्रा\S{0,3}[वब][िेै]|प्रा[0०.]|कम्प|कक्ष|क[0०.]\s*न|स्कूल|कालेज|कॉलेज|पंचायत|भवन")


def building_column(texts: list[str], station: int) -> int | None:
    """The column whose boxes name schools, rooms and halls; None when no column stands out."""
    hits = [len(_BUILDING.findall(t)) if k > station else 0 for k, t in enumerate(texts)]
    best = int(np.argmax(hits)) if hits else 0
    second = sorted(hits)[-2] if len(hits) > 1 else 0
    return best if hits and hits[best] >= 4 and hits[best] >= 1.5 * second else None


def check_roles(roles: dict, texts: list[str], widths: list[float], station: int) -> dict:
    """The roles, corrected by what a page's boxes say."""
    last = len(texts) - 1
    named = building_column(texts, station)
    if named is not None and named != roles.get("building"):
        area = named + 1 if named + 1 <= last else None
        roles.update(building=named, area=area,
                     locality=named - 1 if named - 1 > station and widths[named - 1] > 0.5 * widths[station] else None)
    area = roles.get("area")
    if area is not None and len(texts) < 10 and area + 1 < last and widths[area] < 0.35 * widths[area + 1]:
        area = roles["area"] = area + 1                # a narrow column numbers the areas
    if area is not None and area <= last and len(re.findall(r"वर्ग|मी[0०.]", texts[area])) >= 4:
        roles["area"] = 5 if len(texts) == 10 and station == 0 else None
    return roles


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


def split_lines(gray: np.ndarray, cell: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """A station box that holds several numbers one below the other (the line between them did not
    print), cut between them."""
    x, y, w, h = cell
    if h < 70:
        return [cell]
    ink = (_crop(gray, cell, 6) < scan._DARK)[:, 2:-2]
    lines, start = [], None
    for i, on in enumerate([*(ink.sum(axis=1) >= 2), False]):
        if on and start is None:
            start = i
        elif not on and start is not None:
            if 14 <= i - start <= 70:
                lines.append((start, i))
            start = None
    if not 2 <= len(lines) <= 8:
        return [cell]
    tall = max(e - s for s, e in lines)
    if any(e - s < 0.65 * tall for s, e in lines) or any(b[0] - a[1] < 0.8 * tall for a, b in zip(lines, lines[1:])):
        return [cell]
    cuts = [0, *((a[1] + b[0]) // 2 + 6 for a, b in zip(lines, lines[1:])), h]
    return [(x, y + t, w, u - t) for t, u in zip(cuts, cuts[1:])]


def place_columns(centres: list[float], widths: list[float], place: list[float],
                  usual_widths: list[float]) -> tuple[list[int | None], float, float] | None:
    """Which of the list's columns each found column is, when some were lost or added on this page:
    the assignment, in order, whose positions and widths fit best. (index per found column, scale,
    shift) or None. `place` and `usual_widths` are in pixels of a page that shows every column."""
    n, m = len(centres), len(place)
    k = min(n, m)
    if k < 2 or n > 14:
        return None
    best = None
    for mine in combinations(range(n), k):
        if n > m and n - k > 2:
            return None
        c = np.array([centres[i] for i in mine])
        w = np.array([widths[i] for i in mine])
        for theirs in combinations(range(m), k):
            q, v = np.array([place[j] for j in theirs]), np.array([usual_widths[j] for j in theirs])
            scale = (c[-1] - c[0]) / max(q[-1] - q[0], 1)
            if not 0.85 <= scale <= 1.18:
                continue
            shift = float(np.mean(c - scale * q))
            off = float(np.abs(c - scale * q - shift).mean() + np.abs(w - scale * v).mean() + 0.15 * abs(shift))
            if best is None or off < best[0]:
                best = (off, mine, theirs, float(scale), shift)
    if best is None or best[0] > 0.04 * (place[-1] - place[0]) + 12:
        return None
    out: list[int | None] = [None] * n
    for i, j in zip(best[1], best[2]):
        out[i] = j
    return out, best[3], best[4]


def drop_continuations(raw: list[dict]) -> list[dict]:
    """Without the rows that only carry on the station above (its further areas, on rows of their
    own): their area text goes to that station. Header and column-number rows go too."""
    out: list[dict] = []
    for r in raw:
        if scan._CAPTION.search(r["building"]) and r["read"] is None:
            continue
        if re.fullmatch(r"[\d\s]+", r["building"].translate(scan._DEV)):
            continue
        if r["empty"] and not r["building"] and not r["locality"]:
            if out and r["area"]:
                out[-1] = {**out[-1], "area": f"{out[-1]['area']} {r['area']}".strip()}
            continue
        out.append(r)
    return out


def align_gaps(read: list[int | None], boxes: list[list[np.ndarray]], shapes) -> list[int | None]:
    """Between two numbers of the sequence whose distance is not the count of rows between them, each
    row is compared with the numbers missing there, in order. A row gets a number only when its own
    printed digits look more like it than like another number."""
    out = list(read)
    anchors = [(i, n) for i, (n, was) in enumerate(fill_numbers(read)) if was]
    for (i, a), (j, b) in zip(anchors, anchors[1:]):
        rows, numbers = list(range(i + 1, j)), list(range(a + 1, b))
        if not rows or not numbers or len(rows) > 60 or len(numbers) > 80:
            continue
        like = [[shapes.likeness(boxes[r], n) for n in numbers] for r in rows]
        best = np.zeros((len(rows) + 1, len(numbers) + 1))
        for r in range(len(rows) - 1, -1, -1):
            for n in range(len(numbers) - 1, -1, -1):
                best[r, n] = max(best[r + 1, n], best[r, n + 1])
                if (v := like[r][n]) is not None and v > 0:
                    best[r, n] = max(best[r, n], v + 0.05 + best[r + 1, n + 1])
        r = n = 0
        for k in rows:
            out[k] = None
        while r < len(rows) and n < len(numbers):
            v = like[r][n]
            if v is not None and v > 0 and best[r, n] == v + 0.05 + best[r + 1, n + 1]:
                out[rows[r]] = numbers[n]
                r, n = r + 1, n + 1
            elif best[r, n] == best[r + 1, n]:
                r += 1
            else:
                n += 1
    return out


def learnt_readings(boxes: list[list[np.ndarray]], read: list[int | None]) -> list[int | None]:
    """The numbers re-read by the list's own digit shapes; the readings given when those cannot be
    learnt. Boxes between two agreeing numbers teach too: their number follows from their place."""
    first = read
    for _ in range(4):
        numbered = fill_numbers(read)
        known = [i for i, (_, was) in enumerate(numbered) if was]
        if not known:
            return read
        shapes = digit_shapes.learn(boxes, [n if known[0] <= i <= known[-1] else None
                                            for i, (n, _) in enumerate(numbered)])
        if shapes is None:
            return read
        again = [n for n, _ in map(shapes.number, boxes)]
        # a list whose boxes were mostly unreadable keeps Tesseract's readings where shapes gave none
        again = [a if a is not None else f for a, f in zip(again, first)]
        again = align_gaps(again, boxes, shapes)
        if again == read:
            break
        read = again
    return read


def _number_rows(raw: list[dict], read: list[int | None]) -> tuple[dict[int, PsRow], int, float]:
    """(station rows by number, how many numbers were read, how good the numbering is)."""
    rows: dict[int, PsRow] = {}
    anchors = 0
    for r, (number, was_read) in zip(raw, fill_numbers(read)):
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


def number_list(raw: list[dict]) -> tuple[dict[int, PsRow], int, float]:
    """The fullest reading of the list's rows: with and without the rows whose station box was not
    closed, the numbers as read and as re-read by the list's own digit shapes."""
    found = []
    for rows in (raw, [r for r in raw if r["real"]]):
        for kept in (drop_continuations(rows), [r for r in drop_continuations(rows) if not r["empty"]]):
            read = [r["read"] for r in kept]
            found.append(_number_rows(kept, read))
            boxes = [r["glyphs"] for r in kept]
            starts = [read]
            if (known := digit_shapes.bank()) is not None:
                shown = [known.number(g)[0] for g in boxes]
                starts.append([n if n is not None else t for n, t in zip(shown, read)])
            for start in starts:
                again = learnt_readings(boxes, start)
                if again != read:
                    found.append(_number_rows(kept, again))
                    found.append(_number_rows(kept, [a if a is not None else b for a, b in zip(again, read)]))
    if not found:
        return {}, 0, 0.0
    found.sort(key=lambda f: -f[2])
    rows, anchors, score = found[0]
    rows = dict(rows)
    # a number the fullest reading lacks, read from the page in another one (never one by place)
    for other, _, _ in found[1:]:
        for number, row in other.items():
            if number not in rows and row.remarks is None and min(rows, default=1) - 60 <= number <= max(rows, default=0) \
                    and _fits(rows, number, row.page):
                rows[number] = row
                anchors += 1
    return rows, anchors, score


def _fits(rows: dict[int, PsRow], number: int, page: int) -> bool:
    """The page the number was read on lies between those of its neighbours."""
    below = max((n for n in rows if n < number), default=None)
    above = min((n for n in rows if n > number), default=None)
    return (below is None or rows[below].page <= page) and (above is None or page <= rows[above].page)


def read_cells_list(path: Path, ac_number: int | None = None, *, workers: int = 14) -> scan.ScanResult:
    """OCR one scanned list into station rows. A list that does not read fully is read once more
    with the fullest layout any of its pages shows (the rest lost a column)."""
    res = _read_layout(path, workers=workers)
    if len(res.rows) >= 10 and res.serial_coverage >= 0.9 and res.rows[0].number <= 2:
        return res
    again = _read_layout(path, workers=workers, fewest=res.columns + 1)
    if again is None or len(again.rows) <= len(res.rows):
        return res
    return again


def _read_layout(path: Path, *, workers: int, fewest: int | None = None) -> scan.ScanResult | None:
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

        rot = [rotation] * n

        def layout(p: int):
            return find_columns(find_cells(page_gray(doc, p, rot[p])))
        with ThreadPoolExecutor(3) as few:            # each page is a 9-megapixel picture
            pages = list(few.map(layout, range(n)))
        counts = Counter(len(c) for c in pages if len(c) >= 3)
        if not counts:
            res.warnings.append("no page with a readable table")
            return res if fewest is None else None
        # the fullest layout that enough pages show (others lost a column to a faint line)
        enough = max(2 if n > 4 else 1, 0.2 * sum(counts.values()))
        usual = max((c for c, k in counts.items() if k >= enough and c <= 12), default=counts.most_common(1)[0][0])
        if fewest is not None:
            usual = max((c for c in counts if usual < c <= 12), default=usual)
            if usual < fewest:
                return None
        res.columns = usual
        # a page turned another way from the rest
        for p, cols in enumerate(pages):
            own = rots[p]
            if len(cols) != usual and own is not None and own != rotation:
                turned = find_columns(find_cells(page_gray(doc, p, own)))
                if len(turned) == usual or abs(len(turned) - usual) < abs(len(cols) - usual) - 2:
                    rot[p], pages[p] = own, turned
            if not 3 <= len(pages[p]) <= 12:           # its direction is not known: the one that shows the table
                for way in (90, 270):
                    turned = find_columns(find_cells(page_gray(doc, p, (rotation + way) % 360)))
                    if len(turned) == usual:
                        first = [np.median([c[2] for c in col]) for col in turned]
                        if first[0] < 0.6 * max(first):
                            rot[p], pages[p] = (rotation + way) % 360, turned
                            break
        full = [p for p, c in enumerate(pages) if len(c) == usual]
        middle = lambda col: float(np.median([c[0] + c[2] / 2 for c in col]))
        breadth = lambda col: float(np.median([c[2] for c in col]))
        # each column's place, from the pages that show all of them
        place = [float(v) for v in np.median([[middle(col) - middle(pages[p][0]) for col in pages[p]] for p in full], axis=0)]
        origin = float(np.median([middle(pages[p][0]) for p in full]))
        widths = [float(v) for v in np.median([[breadth(col) for col in pages[p]] for p in full], axis=0)]
        placed: list[tuple[list, float, float] | None] = []
        for cols in pages:
            if len(cols) == usual:
                placed.append((list(cols), 1.0, middle(cols[0])))
                continue
            fit = place_columns([middle(c) - origin for c in cols], [breadth(c) for c in cols], place, widths)
            if fit is None:
                placed.append(None)
                continue
            by: list = [[] for _ in range(usual)]
            for col, j in zip(cols, fit[0]):
                if j is not None:
                    by[j] = col
            placed.append((by, fit[1], fit[2] + origin))

        # the station column is the one whose numbers follow one another (some lists put a tehsil,
        # serial or polling-centre column before it)
        tried = sorted({full[len(full) * q // 4] for q in (1, 2, 3)})
        scores = []
        for p in tried:
            gray = page_gray(doc, p, rot[p])
            scores.append([sequence_score([scan.read_number(t) for t in pool.map(
                lambda c: scan._digits(_crop(gray, c)), pages[p][k])]) for k in range(min(4, usual - 1))])
        total = np.sum(scores, axis=0)
        station = int(np.argmax(total)) if max(total) >= 4 and max(total) > 1.3 * max(total[0], 0) else 0
        # close scores: the column that numbers the most boxes over the whole list
        close = [k for k in range(len(total)) if max(total) >= 4 and total[k] >= 0.35 * max(total)]
        if len(close) > 1:
            def chained(k: int) -> int:
                boxes = []
                for p in full[:24]:
                    gray = page_gray(doc, p, rot[p])
                    boxes += list(pool.map(lambda c: scan.read_number(scan._digits(_crop(gray, c))), pages[p][k]))
                return sum(was for _, was in fill_numbers(boxes))
            station = max(close, key=chained)
        gray = page_gray(doc, full[0], rot[full[0]])
        captions = [" ".join(scan._text(_crop(gray, c)) for c in col[:2]) for col in pages[full[0]]]
        roles = scan.roles_from_captions(captions)
        # "मतदान क्षेत्र" heads the area, which follows the building: before it, it is the locality
        if roles and roles["area"] is not None and roles["building"] is not None and roles["area"] < roles["building"]:
            roles["locality"], roles["area"] = roles["area"], roles["building"] + 1
        if roles is None or roles["building"] is None or roles["building"] <= station:
            roles = (dict(scan.DEFAULT_ROLES[10]) if usual == 10 and station == 0 else guess_roles(widths, station))
        # what the boxes say decides over captions and shape: the building column names schools and
        # rooms, and a room's size ("20 वर्ग मी०") is not the polling area
        p = full[len(full) // 2]
        sample = page_gray(doc, p, rot[p])
        texts = [" ".join(t for t, _ in _column_text(sample, col[:14])) if k > station else ""
                 for k, col in enumerate(pages[p])]
        roles = check_roles(dict(roles), texts, widths, station)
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
            if len(cols) < 2 or placed[p] is None:
                info.skipped = "table not found"
                continue
            by_place, scale, left = placed[p]
            gray = page_gray(doc, p, rot[p])
            closed = [s for c in by_place[station] for s in split_lines(gray, c)]
            real = set(closed)
            stations = complete_rows(closed, by_place[partner] if partner != station else [],
                                     (int(left + scale * (place[station] - widths[station] / 2)), int(scale * widths[station])))
            if not stations:
                info.skipped = "station column not found"
                continue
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
                box = digit_shapes.glyphs(_crop(gray, stations[i]))
                raw.append(dict(page=p + 1, real=stations[i] in real, read=scan.read_number(numbers[i]), glyphs=box,
                                empty=not box and not numbers[i], electors=e
                                if e is not None and scan.MIN_ELECTORS <= e <= scan.MAX_ELECTORS else None,
                                confidence=round(sum(conf) / len(conf) / 100, 3) if conf else 0.0,
                                **{r: text[r][i][0] for r in text}))
            info.rows = len(stations)
    rows, anchors, _ = number_list(raw)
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
