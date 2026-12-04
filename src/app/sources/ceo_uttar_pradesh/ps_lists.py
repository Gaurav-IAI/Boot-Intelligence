"""District "List of Polling Stations" pages for Uttar Pradesh.

The CEO indexes one page per district. Since November 2026 that index is the *final* list
of polling stations 2026 (https://ceouttarpradesh.nic.in/Final.aspx), which replaced the
draft lists of 04-07-2026 (Draft_List_PS_2025.aspx, which now serves the home page). Each
District Election Officer posts one or more PDFs per assembly constituency there, each
district laid out differently, so a link is attributed to a constituency only when its
label carries a number that is one of *that district's* AC numbers (labels also carry
serials: "5 90- Agra Rural").

Fallbacks are used only where a district's indexed page cannot be: Ghaziabad's has refused
scripted requests; its lists issued for the SIR 2026 roll (dated 06-11-2025) are text and
are read from the district's S3WaaS host, which serves the same site.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ...http_client import HttpClient

SOURCE_UP_PS_LIST = "ceo_up_ps_list_2026"
CEO_INDEX = "https://ceouttarpradesh.nic.in/Final.aspx"
INDEX_DATED = "final-2026"          # the index carries no date; district pages date their own lists
DRAFT_INDEX = "https://ceouttarpradesh.nic.in/Draft_List_PS_2025.aspx"     # 2026-07-04, withdrawn

# CEO index spelling -> ECI spelling (as stored)
DISTRICT_ALIASES = {
    "Bulandsahar": "Bulandshahr", "Pryagraj": "Prayagraj",            # draft index
    "Ambedkarnagar": "Ambedkar Nagar", "Bagpat": "Baghpat", "Farrukkhabad": "Farrukhabad",
    "GB Nagar": "Gautam Buddha Nagar", "Mahrajganj": "Maharajganj", "Muzaffernagar": "Muzaffarnagar",
    "Pillbhit": "Pilibhit", "Rae bareli": "Raebareli", "Rae Bareli": "Raebareli",
    "SK Nagar": "Sant Kabir Nagar", "Siddarthnagar": "Siddharthnagar", "Sonebhadra": "Sonbhadra",
    "Sravasti": "Shrawasti", "Varansi": "Varanasi",
}

# District pages that spell a constituency differently from the ECI ("Ramnagar" is matched
# without spaces already).
AC_NAME_ALIASES: dict[int, list[str]] = {292: ["Gainsadi", "गैन्सड़ी"]}

# Used when the indexed page fails or yields no list.
DISTRICT_FALLBACKS: dict[str, dict[str, str]] = {
    "Ghaziabad": {
        "url": "https://s36da9003b743b65f4c0ccd295cc484e57.s3waas.gov.in/en/list-of-polling-station-2025/",
        "public_url": "https://ghaziabad.nic.in/en/list-of-polling-station-2025/",
        "dated": "2025-11-06",
    },
}
# kept for callers that list the checked pages
DISTRICT_OVERRIDES = DISTRICT_FALLBACKS
DISTRICT_PS_PAGES = DISTRICT_FALLBACKS


@dataclass(frozen=True)
class PsListEntry:
    district: str
    ac_number: int
    label: str
    url: str


def parse_ceo_index(html: str) -> dict[str, str]:
    """District (ECI spelling) -> the page the CEO index links for it."""
    soup = BeautifulSoup(html, "lxml")
    out: dict[str, str] = {}
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        a = tr.find("a", href=True)
        if a and len(tds) >= 2:
            name = " ".join(tds[1].get_text(" ", strip=True).split())
            out[DISTRICT_ALIASES.get(name, name)] = a["href"].strip()
    return out


_DRIVE_FILE = re.compile(r"^https?://drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:[^#]*&)?id=)([\w-]{20,})")


def document_url(href: str, page_url: str = "") -> str | None:
    """The downloadable URL of a link to a list: a PDF, or a shared Google Drive file (some
    districts publish there); None for anything else."""
    url = urljoin(page_url, href.strip())
    if url.lower().split("?")[0].endswith(".pdf"):
        return url
    m = _DRIVE_FILE.match(url)
    if m:
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    return None


_DRIVE_FOLDER = re.compile(r"^https?://drive\.google\.com/drive/(?:u/\d+/)?folders/([\w-]{20,})")


def fetchable_page(url: str) -> str:
    """The URL to fetch for a district's list page. A shared Google Drive folder (some districts
    publish there) is read through Drive's plain embedded listing, whose links carry the file
    names ("103 अलीगंज.pdf")."""
    m = _DRIVE_FOLDER.match(url)
    return f"https://drive.google.com/embeddedfolderview?id={m.group(1)}" if m else url


def _labels(a) -> list[str]:
    """Texts that may name the link's constituency, nearest first: the link itself, its table
    cell, then its row / list item / paragraph (which on some pages holds every AC's links)."""
    out = []
    for node in (a, a.find_parent("td"), a.find_parent("tr") or a.find_parent("li") or a.find_parent("p")):
        if node is None:
            continue
        text = " ".join(node.get_text(" ", strip=True).split())
        if node is not a:
            text = (text + " " + " ".join(a.get_text(" ", strip=True).split())).strip()
        if text and text not in out:
            out.append(text)
    return out


def _by_number(label: str, ac_numbers: set[int], state_acs: dict[int, list[str]] | None) -> set[int]:
    hits = {int(n) for n in re.findall(r"(?<!\d)0*(\d{1,3})(?!\d)", label)} & ac_numbers
    if len(hits) != 1 and state_acs:
        low = label.casefold()
        hits = {n for n in (int(x) for x in re.findall(r"(?<!\d)0*(\d{1,3})\s*[–\-_]", label))
                if any(len(nm) >= 3 and nm.casefold() in low for nm in state_acs.get(n, ()))}
    return hits


def _by_name(label: str, ac_numbers: set[int], state_acs: dict[int, list[str]] | None) -> set[int]:
    """The district's AC whose (English or Hindi) name the label carries; when one name contains
    another ("Saharanpur Nagar" / "Saharanpur") the longest match decides."""
    if not state_acs:
        return set()
    low = label.casefold()
    compact = re.sub(r"\s+", "", low)
    # English words of the label, and runs of up to three of them written together, so
    # "Ramnagar" matches "Ram Nagar" (and "Ram Nagar" matches "Ramnagar")
    words = re.findall(r"[a-z]+", low)
    joined = {"".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, min(i + 4, len(words) + 1))}
    found: dict[int, int] = {}
    for n in ac_numbers:
        for nm in list(state_acs.get(n, ())) + AC_NAME_ALIASES.get(n, []):
            nm = " ".join(nm.casefold().split())
            if len(nm) < 3:
                continue
            if nm.isascii():
                hit = (re.search(rf"(?<![a-z]){re.escape(nm)}(?![a-z])", low)
                       or nm.replace(" ", "") in joined)
            else:
                hit = nm in low or nm.replace(" ", "") in compact
            if hit:
                found[n] = max(found.get(n, 0), len(nm))
    if not found:
        return set()
    longest = max(found.values())
    return {n for n, ln in found.items() if ln == longest}


def parse_district_page(html: str, district: str, ac_numbers: set[int] | None = None,
                        page_url: str = "", state_acs: dict[int, list[str]] | None = None) -> list[PsListEntry]:
    """List links (PDFs or shared Drive files) attributable to one AC.

    With `ac_numbers` (the district's ACs) the link's own text is tried first, then its table
    cell, then its whole row: the first of those that names exactly one constituency decides —
    by one of the district's AC numbers; else by exactly one "NN-Name" style number that is an
    AC of the state (`state_acs`: number -> names) *and* whose name is in the label too (a
    constituency split across districts is listed by both, while a bare "207-" may be a station
    number); else by the name of exactly one of the district's ACs ("तुलसीपुर (TULSIPUR)").
    Without `ac_numbers`, the label must start with the number ("055 – Sahibabad")."""
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        url = document_url(a["href"], page_url)
        if url is None:
            continue
        labels = _labels(a)
        number, used = None, labels[-1] if labels else ""
        if ac_numbers:
            for rule in (_by_number, _by_name):
                for label in labels:
                    hits = rule(label, ac_numbers, state_acs)
                    if len(hits) == 1:
                        number, used = hits.pop(), label
                        break
                if number is not None:
                    break
        else:
            for label in labels:
                m = re.match(r"^\s*0*(\d{1,3})\s*[–\-]", label)
                if m:
                    number, used = int(m.group(1)), label
                    break
        if number is None:
            continue
        if (number, url) not in seen:
            seen.add((number, url))
            out.append(PsListEntry(district, number, used[:120], url))
    return out


class UpPsListClient:
    def __init__(self, http: HttpClient) -> None:
        self.http = http
        self._index: dict[str, str] | None = None

    def index(self) -> dict[str, str]:
        if self._index is None:
            self._index = parse_ceo_index(self.http.get_text(CEO_INDEX))
        return self._index

    def districts(self) -> list[str]:
        return sorted(set(self.index()) | set(DISTRICT_FALLBACKS))

    def page(self, district: str) -> tuple[str, str]:
        """(url fetched, date of the lists) for a district: its indexed page, else its fallback."""
        if district in self.index():
            return self.index()[district], INDEX_DATED
        if district in DISTRICT_FALLBACKS:
            o = DISTRICT_FALLBACKS[district]
            return o["url"], o["dated"]
        raise LookupError(f"{district} is not in the CEO's polling-station index")

    def list_acs(self, district: str, ac_numbers: set[int] | None = None,
                 state_acs: dict[int, list[str]] | None = None) -> list[PsListEntry]:
        """The district's AC lists from its indexed page; when that page cannot be used and the
        district has a checked fallback page, from the fallback (labels there start with the AC
        number)."""
        error: Exception | None = None
        if district in self.index():
            url = fetchable_page(self.index()[district])
            try:
                html = self.http.get_text(url)
                if "Blocked site" in html[:3000]:
                    raise LookupError(f"{district} page refuses scripted requests: {url}")
                entries = parse_district_page(html, district, ac_numbers, page_url=url, state_acs=state_acs)
                if entries or district not in DISTRICT_FALLBACKS:
                    return entries
            except Exception as exc:
                if district not in DISTRICT_FALLBACKS:
                    raise
                error = exc
        if district not in DISTRICT_FALLBACKS:
            raise LookupError(f"{district} is not in the CEO's polling-station index")
        url = DISTRICT_FALLBACKS[district]["url"]
        html = self.http.get_text(url)
        if "Blocked site" in html[:3000]:
            raise LookupError(f"{district} pages refuse scripted requests: {url}"
                              + (f" (indexed page: {error})" if error else ""))
        return parse_district_page(html, district, None, page_url=url, state_acs=state_acs)
