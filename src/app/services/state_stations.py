"""Current polling stations for Uttar Pradesh, from district polling-station lists.

Loaded on request (`python -m app stations`), like the UP Form 20 results. Every
district listed in the CEO's index is covered (see sources/ceo_uttar_pradesh/ps_lists.py
for which lists that means). For each (district, AC) the candidate PDFs on the district
page are tried — a district may post several annexures per AC — and the one that reads
best is kept. A list is stored only when it reads cleanly: every page's column header
found, at least 90% of station numbers present over the list's own range, and elector
counts on at least 90% of rows. Scanned lists are recorded as blocked (OCR required).

Stations are matched to the AC by number inside Uttar Pradesh only. A constituency split
across two districts gets each district's part of the list.
"""
from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from dataclasses import dataclass, field, replace

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..config import settings
from ..database import repositories as repo
from ..database.models import (
    AssemblyConstituency, District, Election, ElectionResult, PollingStation, SourceFetch, State,
)
from ..extraction.ocr.ps_list_up_cells import PARSER_NAME as CELLS_READER
from ..extraction.ocr.ps_list_up_cells import PARSER_VERSION as CELLS_VERSION
from ..extraction.parsers.ps_list_up import PARSER_NAME, PARSER_VERSION, parse_ps_list_up
from ..extraction.pdf.downloader import download_pdf
from ..http_client import HttpClient
from ..sources.ceo_uttar_pradesh.ps_lists import SOURCE_UP_PS_LIST, UpPsListClient
from .state_results import UP, state_ac

log = logging.getLogger(__name__)

EDITION_CURRENT = "SIR-2026"
OCR_READER = f"{CELLS_READER}/{CELLS_VERSION}"
MIN_COVERAGE = 0.9
MIN_ELECTOR_SHARE = 0.9
MAX_CANDIDATES = 3
# one PDF with the lists of several constituencies: the pages (first, last) of each
COMBINED_LISTS = {
    "https://cdn.s3waas.gov.in/s3f0935e4cd5920aa6c7c996a5ee53a70f/uploads/2026/11/17954416655803.pdf":
        {226: (1, 16), 227: (17, 31)},                # Lalitpur, final list of November 2026
}
# lists seen by eye to end, signed, at fewer stations than the AC's last booths suggest
CHECKED_SIZES = {175: 286}          # Lucknow Cantt, final list of November 2026
# the July 2026 draft. An older upload is used only where the constituency has no list at all,
# and every station carries the month of its list.
OLDEST_EDITION = "2026/07"
MIN_SIZE_SHARE = 0.8            # of the constituency's known size; below it a list is incomplete


@dataclass
class StationsRun:
    tally: Counter = field(default_factory=Counter)
    stations: int = 0
    ocr_stations: int = 0
    electors: int = 0
    warnings: list[str] = field(default_factory=list)
    blocked_by: Counter = field(default_factory=Counter)

    def summary(self) -> str:
        why = ", ".join(f"{n} {k}" for k, n in self.blocked_by.most_common())
        ocr = f", {self.ocr_stations:,} of them read by OCR" if self.ocr_stations else ""
        return (f"{UP} polling stations: {self.tally['stored']} list(s) stored "
                f"({self.stations:,} stations{ocr}, {self.electors:,} electors listed), "
                f"{self.tally['skipped']} already done, {self.tally['blocked']} blocked"
                f"{f' ({why})' if why else ''}, {self.tally['failed']} failed")


def _slug(district: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", district.lower()).strip("-")


def note_prefix(district: str, ac: int) -> str:
    return f"ps-list-up parser={PARSER_NAME}/{PARSER_VERSION} district={_slug(district)} ac={ac} "


def _done(db: Session) -> set[tuple[str, int]]:
    like = f"ps-list-up parser={PARSER_NAME}/{PARSER_VERSION} district=%"
    out = set()
    for (n,) in db.query(SourceFetch.note).filter(SourceFetch.note.like(like)):
        m = re.search(r" district=(\S+) ac=(\d+) status=(stored|blocked)", n or "")
        # a list only OCR failed on is tried again when the OCR reader changes
        if m and ("status=blocked:ocr" not in n or f"reader={OCR_READER}" in n):
            out.add((m.group(1), int(m.group(2))))
    return out


def _district_acs(db: Session, district: str) -> set[int]:
    return {n for (n,) in db.query(AssemblyConstituency.ac_number)
            .join(District, AssemblyConstituency.district_id == District.id)
            .join(State, District.state_id == State.id)
            .filter(State.state_name == UP, District.district_name == district,
                    AssemblyConstituency.delimitation == "current")}


def _state_acs(db: Session) -> dict[int, list[str]]:
    """AC number -> its names (English, Hindi) across the state."""
    return {n: [x for x in (name, local) if x] for n, name, local in db.query(
                AssemblyConstituency.ac_number, AssemblyConstituency.ac_name, AssemblyConstituency.ac_name_local)
            .join(District, AssemblyConstituency.district_id == District.id)
            .join(State, District.state_id == State.id)
            .filter(State.state_name == UP, AssemblyConstituency.delimitation == "current")}


def _replace(db: Session, ac: AssemblyConstituency, district: str) -> int:
    """Delete every station an earlier list stored for this AC, so nothing of it — an elector
    count above all — stays attached to a number the new list gives to another station. Only
    another district's part of the AC, stored by this parser version, is left alone."""
    like = f"ps-list-up parser={PARSER_NAME}/{PARSER_VERSION} district=% ac={ac.ac_number} status=stored%"
    others = {u for u, n in db.query(SourceFetch.url, SourceFetch.note).filter(SourceFetch.note.like(like))
              if f"district={_slug(district)} " not in n}
    old = [s for s in db.query(PollingStation).filter(
               PollingStation.ac_id == ac.id, PollingStation.edition == EDITION_CURRENT,
               PollingStation.source == SOURCE_UP_PS_LIST)
           if s.source_url not in others]
    for s in old:
        db.delete(s)
    db.flush()
    return len(old)


_PART = re.compile(r"(?i)\bpart\b|आंशिक|भाग")


def _stored_url(db: Session, ac: AssemblyConstituency) -> str | None:
    return (db.query(PollingStation.source_url).filter(
        PollingStation.ac_id == ac.id, PollingStation.edition == EDITION_CURRENT,
        PollingStation.source == SOURCE_UP_PS_LIST).limit(1).scalar())


def _known_size(db: Session, ac: AssemblyConstituency) -> int:
    """Booths the AC had in its latest Form 20 (0 when none is stored)."""
    counts = (db.query(func.count(ElectionResult.id)).join(Election, Election.id == ElectionResult.election_id)
              .filter(Election.state == UP, ElectionResult.ac_number == ac.ac_number)
              .group_by(Election.election_year).order_by(Election.election_year.desc()).all())
    return next((n for (n,) in counts if n >= 100), 0)


def _incomplete(db: Session, ac: AssemblyConstituency, district: str, entry, parsed) -> str:
    """Why the list cannot be the whole constituency, else ''. A part listed by another district,
    or labelled as a part, is not expected to be whole."""
    home = ac.district.district_name if ac.district else None
    if home != district or _PART.search(entry.label or ""):
        return ""
    n, first = len(parsed.rows), min(r.number for r in parsed.rows)
    size = CHECKED_SIZES.get(ac.ac_number) or _known_size(db, ac)
    if size and (n < MIN_SIZE_SHARE * size or first > 2):
        return f"partial stations={n} first={first} expected~{size}"
    return ""


def _mostly_images(path) -> bool:
    """True when most pages carry almost no text (scans, perhaps behind a typed cover page)."""
    import pymupdf
    with pymupdf.open(path) as doc:
        sparse = sum(1 for page in doc if len(page.get_text().strip()) < 100)
        return sparse * 2 > doc.page_count


def _picture_pages(path) -> bool:
    """True when most pages are one page-sized picture: a scan, whatever text a scanner app has
    put behind it (that text is machine guesswork, not the list's)."""
    import pymupdf
    with pymupdf.open(path) as doc:
        full = sum(1 for p in doc if any(
            abs(pymupdf.Rect(i["bbox"]) & p.rect) > 0.6 * abs(p.rect) for i in p.get_image_info()))
        return full * 2 > doc.page_count


def _gate(parsed) -> str:
    """'' when a read list is usable, else why not (the same gate for text and OCR)."""
    n = len(parsed.rows)
    with_electors = sum(r.electors is not None for r in parsed.rows)
    headless = sum("header not found" in w for w in parsed.warnings)
    # counts either read on (nearly) every row, or absent from the text layer altogether (some
    # lists draw them as graphics): then the stations are kept without counts. Counts read on
    # only part of the rows mean the columns were not understood.
    counts_absent = with_electors <= 0.05 * n
    if (n < 10 or parsed.serial_coverage < MIN_COVERAGE or headless
            or not (with_electors >= MIN_ELECTOR_SHARE * n or counts_absent)):
        return (f"layout stations={n} coverage={parsed.serial_coverage:.0%} "
                f"electors={with_electors} headless={headless}")
    if counts_absent:
        for r in parsed.rows:
            r.electors = None
    return ""


def _read(entry, stored, *, ocr: bool) -> tuple[object | None, str, str]:
    """(parsed list, '' or why it is refused, "text" | "ocr")."""
    if stored.is_text_pdf:
        parsed = parse_ps_list_up(stored.path, entry.ac_number)
        if not _picture_pages(stored.path) and (parsed.rows or not _mostly_images(stored.path)):
            return parsed, _gate(parsed), "text"
        # else: scanned table pages, behind a typed cover or under a scanner's own unreadable text
    if not ocr:
        return None, "scanned", "ocr"
    return _read_picture(entry, stored)


def own_pages(entry, path):
    """The list's PDF, or the part of it that is this constituency's when several share one file."""
    pages = COMBINED_LISTS.get(entry.url, {}).get(entry.ac_number)
    if pages is None:
        return path
    import pymupdf
    cut = settings.processed_dir / "ps_list" / f"{path.stem}_p{pages[0]}-{pages[1]}.pdf"
    if not cut.exists():
        cut.parent.mkdir(parents=True, exist_ok=True)
        with pymupdf.open(path) as doc, pymupdf.open() as part:
            part.insert_pdf(doc, from_page=pages[0] - 1, to_page=pages[1] - 1)
            part.save(cut, no_new_id=True)
    return cut


def _read_picture(entry, stored) -> tuple[object, str, str]:
    """The list read by OCR from its page pictures (any PDF has them)."""
    from ..extraction.ocr.ps_list_up_cells import opencv_available, read_cells_cached
    path = own_pages(entry, stored.path)
    if opencv_available():
        parsed = read_cells_cached(path, entry.ac_number)
    else:
        from ..extraction.ocr.ps_list_up_scan import read_scanned_up_list
        parsed = read_scanned_up_list(path, entry.ac_number)
    parsed.printed_total = None
    # OCR counts read on only some rows are withheld; the stations themselves do not depend on them
    if sum(r.electors is not None for r in parsed.rows) < MIN_ELECTOR_SHARE * len(parsed.rows):
        for r in parsed.rows:
            r.electors = None
    why = _gate(parsed)
    return parsed, (f"ocr {why}" if why else ""), "ocr"


_UPLOADED = re.compile(r"/uploads/(\d{4})/(\d{2})/")


def edition_key(url: str) -> str:
    """'YYYY/MM' of an S3WaaS upload (district sites keep each publication's files by month);
    '' when the URL does not say."""
    m = _UPLOADED.search(url)
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def candidates(entries: list) -> list:
    """The lists to try for one AC: only the newest publication when the page carries several
    (a final list beside the draft it replaced), at most MAX_CANDIDATES of them."""
    newest = max((edition_key(e.url) for e in entries), default="")
    if newest:
        # the dated newest first; undated links (shared Drive files) only after them
        entries = ([e for e in entries if edition_key(e.url) == newest]
                   + [e for e in entries if edition_key(e.url) == ""])
    return entries[:MAX_CANDIDATES]


def cache_path(district: str, ac_number: int, url: str):
    """Cached copy named by its URL, so a newer list is never answered by an older download."""
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    return settings.raw_dir / "ps_list" / "up" / _slug(district) / f"AC{ac_number}_{digest}.pdf"


def fetch_list(http: HttpClient, url: str) -> bytes:
    """A list's PDF. A shared Google Drive file too large for Drive's virus scan answers with a
    confirmation form first; it is submitted once."""
    if "drive.google.com" not in url:
        return http.get_pdf(url)
    resp = http.request("GET", url)
    if resp.content.startswith(b"%PDF"):
        return resp.content
    from bs4 import BeautifulSoup
    form = BeautifulSoup(resp.text, "lxml").find("form")
    if form is None or not form.get("action"):
        raise ValueError(f"Google Drive did not serve a PDF for {url} (not shared publicly?)")
    params = {i["name"]: i.get("value", "") for i in form.find_all("input") if i.get("name")}
    resp = http.request("GET", form["action"], params=params)
    if not resp.content.startswith(b"%PDF"):
        raise ValueError(f"Google Drive did not serve a PDF for {url}")
    return resp.content


def ingest_ac(db: Session, http: HttpClient, run: StationsRun, district: str, ac_number: int,
              entries: list, *, resume: bool = True, ocr: bool = False) -> str:
    prefix = note_prefix(district, ac_number)

    def outcome(status: str, detail: str, note: str | None, url: str) -> str:
        if note:
            repo.record_fetch(db, source=SOURCE_UP_PS_LIST, url=url, ok=status == "stored",
                              note=prefix + f"status={note}")
        db.commit()
        if status != "stored":
            run.warnings.append(f"{district} AC{ac_number}: {detail}")
            run.blocked_by[note.split(":", 1)[-1].split()[0] if note else status] += 1
        return status

    ac = state_ac(db, UP, ac_number)
    if ac is None:
        return outcome("blocked", f"no unique current AC {ac_number} in {UP}", "blocked:no-ac", entries[0].url)
    best, reasons = None, []
    tried = candidates(entries)
    month = edition_key(tried[0].url)
    stored_url = _stored_url(db, ac)
    if month and month < OLDEST_EDITION and tried[0].url != stored_url:
        if stored_url and (edition_key(stored_url) or OLDEST_EDITION) > month:
            return outcome("blocked", f"the page only has a list of {month}, older than the stored one",
                           "blocked:old-list", tried[0].url)
        run.warnings.append(f"{district} AC{ac_number}: list of {month}, older than the July 2026 draft")
    for entry in tried:
        dest = cache_path(district, ac_number, entry.url)
        try:
            stored = download_pdf(lambda: fetch_list(http, entry.url), dest, entry.url, resume=resume)
        except Exception as exc:
            reasons.append(f"download failed ({str(exc)[:80]})")
            continue
        repo.record_fetch(db, source=SOURCE_UP_PS_LIST, url=entry.url, ok=True, bytes_received=stored.size_bytes,
                          checksum=stored.sha256, local_path=str(stored.path))
        try:
            parsed, why, method = _read(entry, stored, ocr=ocr)
        except Exception as exc:          # an unreadable PDF, an OCR failure: this candidate only
            reasons.append(f"unreadable ({str(exc)[:80]})")
            continue
        why = why or _incomplete(db, ac, district, entry, parsed)
        if why and method == "text" and ocr:
            # a text list the text reader cannot follow, or whose first pages are scans
            try:
                pictured, why2, method = _read_picture(entry, stored)
            except Exception as exc:
                why2, method = f"ocr failed: {str(exc)[:60]}", "text"
            else:
                why2 = why2 or _incomplete(db, ac, district, entry, pictured)
            if why2:
                why += f" | {why2}"
            else:
                parsed, why = pictured, ""
        if why:
            reasons.append(why)
            continue
        # a text list beats an OCR reading of the same publication; then the most counts, rows
        score = (method == "text", sum(r.electors is not None for r in parsed.rows), len(parsed.rows))
        if best is None or score > best[0]:
            best = (score, entry, parsed, method)
    if best is None:
        url = tried[0].url if tried else entries[0].url
        if reasons and all(r == "scanned" for r in reasons):
            return outcome("blocked", "scanned PDF; OCR required", "blocked:scanned", url)
        if reasons and all(r.startswith("download failed") for r in reasons):
            return outcome("failed", "; ".join(reasons), None, url)
        # the first reason is kept in the note, so the data says why a list was refused
        first = next((r for r in reasons if r.startswith(("layout ", "ocr ", "partial "))), "layout")
        kind = first.split()[0]
        why = first.removeprefix("ocr ").removeprefix("layout").removeprefix("partial").strip()
        return outcome("blocked", "list not read reliably: " + "; ".join(reasons),
                       f"blocked:{kind} {why}".strip() + (f" reader={OCR_READER}" if kind == "ocr" else ""), url)

    _, entry, parsed, method = best
    _replace(db, ac, district)
    for r in parsed.rows:
        repo.upsert_polling_station(
            db, ac=ac, part_number=r.number, edition=EDITION_CURRENT, source=SOURCE_UP_PS_LIST,
            source_url=entry.url, polling_station_number=r.number,
            polling_station_name=r.building, polling_station_name_local=r.building,
            polling_station_address=r.locality, area_description=r.area,
            elector_count=r.electors, extraction_method=method,
            extraction_confidence=round(r.confidence, 3), list_month=edition_key(entry.url) or None)
    n = len(parsed.rows)
    with_electors = sum(r.electors is not None for r in parsed.rows)
    listed = sum(r.electors or 0 for r in parsed.rows)
    for w in parsed.warnings:
        run.warnings.append(f"{district} AC{ac_number}: {w}")
    if method == "ocr":
        run.warnings.append(f"{district} AC{ac_number}: {n} stations read by OCR from a scanned list "
                            "(stored as review required)")
    if parsed.printed_total is not None and parsed.printed_total != listed:
        run.warnings.append(f"{district} AC{ac_number}: station electors sum to {listed:,} "
                            f"({n - with_electors} withheld) but the list prints a total of "
                            f"{parsed.printed_total:,}")
    if with_electors == 0:
        run.warnings.append(f"{district} AC{ac_number}: elector counts are not in the PDF's text "
                            "(drawn as graphics); stations stored without counts")
    low = sum(r.confidence < 0.9 for r in parsed.rows)
    if low and method == "text":
        run.warnings.append(f"{district} AC{ac_number}: {low} station name(s) only partly decoded")
    run.stations += n
    run.electors += listed
    run.ocr_stations += n if method == "ocr" else 0
    return outcome("stored", f"{n} stations", f"stored stations={n} method={method}", entry.url)


def _record_district(db: Session, district: str, client: UpPsListClient, *, ok: bool, status: str) -> None:
    """A district-level outcome (no AC number), so a district that yields nothing is visible in
    the data and not only in one run's console output. Not counted as done: it is retried."""
    try:
        url = client.page(district)[0]
    except LookupError:
        url = ""
    repo.record_fetch(db, source=SOURCE_UP_PS_LIST, url=url, ok=ok,
                      note=f"ps-list-up parser={PARSER_NAME}/{PARSER_VERSION} district={_slug(district)} "
                           f"status={status}")
    db.commit()


def load_up_polling_stations(db: Session, http: HttpClient, *, districts: list[str] | None = None,
                             acs: tuple[int, ...] | None = None, resume: bool = True,
                             refresh: bool = False, ocr: bool = False) -> StationsRun:
    """Load the district lists. With `ocr`, scanned lists are read by OCR (rows stored as
    extraction_method="ocr", shown as review required); without it they are blocked:scanned."""
    client = UpPsListClient(http)
    available = client.districts()
    names = districts or available
    unknown = [d for d in names if d not in available]
    if unknown:
        raise LookupError(f"no polling-station page for {', '.join(unknown)}; "
                          f"available: {', '.join(available)}")
    run = StationsRun()
    done = set() if refresh else _done(db)
    state_acs = _state_acs(db)
    for district in names:
        try:
            entries = client.list_acs(district, _district_acs(db, district), state_acs)
        except Exception as exc:
            run.tally["failed"] += 1
            run.warnings.append(f"{district} page: {str(exc)[:200]}")
            _record_district(db, district, client, ok=False, status="failed:page")
            continue
        if not entries:
            run.tally["blocked"] += 1
            run.blocked_by["no-lists"] += 1
            run.warnings.append(f"{district}: no polling-station PDFs recognised on {client.page(district)[0]}")
            _record_district(db, district, client, ok=False, status="blocked:no-lists")
            continue
        by_ac: dict[int, list] = {}
        for e in entries:
            by_ac.setdefault(e.ac_number, []).append(e)
            for other in set(COMBINED_LISTS.get(e.url, {})) - {e.ac_number}:
                by_ac.setdefault(other, []).append(replace(e, ac_number=other))
        # the district's ACs its page gives no list for: recorded (not as done, so a later run
        # looks again) and reported, never silently absent
        for number in sorted(_district_acs(db, district) - set(by_ac)):
            if (acs and number not in acs) or (_slug(district), number) in done:
                continue
            run.tally["blocked"] += 1
            run.blocked_by["unlisted"] += 1
            run.warnings.append(f"{district} AC{number}: no list attributable to it on {client.page(district)[0]}")
            repo.record_fetch(db, source=SOURCE_UP_PS_LIST, url=client.page(district)[0], ok=False,
                              note=note_prefix(district, number) + "status=missing:unlisted")
        db.commit()
        for number, group in sorted(by_ac.items()):
            if acs and number not in acs:
                continue
            if (_slug(district), number) in done:
                run.tally["skipped"] += 1
                continue
            try:
                status = ingest_ac(db, http, run, district, number, group, resume=resume, ocr=ocr)
            except Exception as exc:
                db.rollback()
                status = "failed"
                run.warnings.append(f"{district} AC{number}: {str(exc)[:200]}")
            run.tally[status] += 1
            log.info("%s AC%s -> %s", district, number, status)
    return run
