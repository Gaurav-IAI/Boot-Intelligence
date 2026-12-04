"""Uttar Pradesh district polling-station lists (SIR 2026).

Fixtures are real Ghaziabad documents (fetched 2026-09-26): the district page, the
first three pages of 55 Sahibabad (Annexure-1, mis-mapped visual-order font, an edit
patch over station 39) and all of 58 Dholana (Annexure-3: header on page 1 only, a
different font, a partial constituency, and a printed elector total).
"""
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.database import repositories as repo
from app.database.models import Base, PollingStation, SourceFetch
from app.extraction.parsers.ps_list_up import decode, detect_font, fix_visual_unicode, parse_ps_list_up
from app.services import state_stations as ss
from app.sources.ceo_uttar_pradesh.ps_lists import CEO_INDEX, parse_ceo_index, parse_district_page

FX = Path(__file__).parent / "fixtures"
AC55 = FX / "ps_list_up_ac55_p1-3.pdf"
AC58 = FX / "ps_list_up_ac58_annexure3.pdf"


class TestDecoding:
    @pytest.mark.parametrize("raw, text", [
        ("कàपोिजटͪ वघालय", "कम्पोजिटविद्यालय"),
        ("भोपुरालालगेटमिÛदरवालȣ", "भोपुरालालगेटमन्दिरवाली"),
        ("ĒेटवेपिÞलकèकूल", "ग्रेटवेपब्लिकस्कूल"),
        ("शिÈतखÖड-3 इिÛदरापुरम", "शक्तिखण्ड-3 इन्दिरापुरम"),
        ("हष[ ǒबहार", "हर्ष बिहार"),
        ("साǑहबाबाद", "साहिबाबाद"),
    ])
    def test_visual_order_font(self, raw, text):
        assert fix_visual_unicode(raw) == text

    def test_kruti_dev_words_and_punctuation(self):
        assert decode("uxj fuxe xkft;kckn")[0] == "नगर निगम गाजियाबाद"
        assert decode("[k.M")[0] == "खण्ड"                  # "[" is Kruti ख, not the reph glyph
        assert decode("gkml]")[0] == "हाउस,"

    def test_font_b_is_repaired_with_the_shared_table(self):
        assert decode("दयावती मोदी कɊा जू०हा० ˋूल", "B")[0] == "दयावती मोदी कन्या जू०हा० स्कूल"
        assert detect_font("कƗ-3 ˋूल पाकŊ") == "B" and detect_font("कàपोिजटͪ क¢") == "A"


class TestAnnexure1:
    r = parse_ps_list_up(AC55, 55)

    def test_rows(self):
        assert self.r.font == "A"
        assert [x.number for x in self.r.rows] == list(range(1, 51))
        assert all(x.electors for x in self.r.rows)

    def test_first_station(self):
        x = self.r.rows[0]
        assert (x.number, x.electors) == (1, 1082)
        assert x.locality == "भौपुरा नगर निगम गाजियाबाद"
        assert x.building == "कम्पोजिटविद्यालयभौपुराकक्ष सं0 1"

    def test_edit_patch_is_one_station(self):
        x = next(y for y in self.r.rows if y.number == 39)
        assert x.electors == 600 and sum(1 for y in self.r.rows if y.number == 39) == 1


class TestAnnexure3:
    r = parse_ps_list_up(AC58, 58)

    def test_header_on_first_page_only_and_partial_constituency(self):
        numbers = [x.number for x in self.r.rows]
        assert self.r.font == "B" and numbers == list(range(335, 480))
        assert self.r.serial_coverage == 1.0                  # over its own range, not 1..479
        assert not [w for w in self.r.warnings if "header" in w]

    def test_station_electors_add_up_to_the_printed_total(self):
        assert self.r.printed_total == 123985 == sum(x.electors for x in self.r.rows)
        x = self.r.rows[0]
        assert (x.number, x.electors, x.building, x.area) == (335, 1119, "प्रा0 वि0 कनौजा कक्ष-1", "कनौजा भाग-1")


def test_district_page_lists_one_pdf_per_constituency():
    entries = parse_district_page((FX / "up_ps_list_ghaziabad_2025.html").read_text(encoding="utf-8"), "Ghaziabad")
    assert sorted(e.ac_number for e in entries) == [53, 54, 55, 56, 57, 58]
    assert next(e for e in entries if e.ac_number == 55).url.endswith("/2025/11/17627801114818.pdf")


# --------------------------------------------------------------------------
class FakeHttp:
    """The final CEO index; every district page is Ghaziabad's (labels "055 – Sahibabad")."""

    def get_text(self, url, **kw):
        name = "up_ceo_ps_list_final_index.html" if url == CEO_INDEX else "up_ps_list_ghaziabad_2025.html"
        return (FX / name).read_text(encoding="utf-8")

    def get_pdf(self, url, **kw):
        return AC58.read_bytes() if url.endswith("17627801729503.pdf") else AC55.read_bytes()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "raw_dir", tmp_path)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        for code, name, ext in (("S24", "Uttar Pradesh", 23), ("S28", "Uttarakhand", 27)):
            st = repo.upsert_state(s, state_code=code, state_name=name, state_name_local=None, state_type="ST",
                                   external_id=ext, source="eci_gateway_api", source_url="u")
            d = repo.upsert_district(s, state=st, district_code=f"{code}01", district_number=1,
                                     district_name="Ghaziabad" if code == "S24" else "Dehradun",
                                     district_name_local=None, source="eci_gateway_api", source_url="u")
            repo.upsert_ac(s, district=d, ac_number=58, ac_name=f"AC 58 {code}", source="eci_gateway_api")
        s.commit()
        yield s


def test_ingestion_stores_within_the_state_and_is_resumable(db):
    run = ss.load_up_polling_stations(db, FakeHttp(), districts=["Ghaziabad"], acs=(58,))
    assert run.tally["stored"] == 1 and run.stations == 145 and run.electors == 123985
    up58 = ss.state_ac(db, "Uttar Pradesh", 58)
    uk58 = ss.state_ac(db, "Uttarakhand", 58)
    assert db.query(PollingStation).filter(PollingStation.ac_id == up58.id).count() == 145
    assert db.query(PollingStation).filter(PollingStation.ac_id == uk58.id).count() == 0
    assert not [w for w in run.warnings if "prints a total" in w]
    again = ss.load_up_polling_stations(db, FakeHttp(), districts=["Ghaziabad"], acs=(58,))
    assert again.tally["skipped"] == 1
    assert db.query(SourceFetch).filter(SourceFetch.note.like("ps-list-up %status=stored%")).count() == 1


def test_a_list_for_a_constituency_not_in_the_state_is_not_stored(db):
    # this database has no AC 55 in Uttar Pradesh: the list is never attached to an AC with
    # that number elsewhere (on the indexed page it is not even attributed: 55 is not one of
    # the district's ACs)
    run = ss.load_up_polling_stations(db, FakeHttp(), districts=["Ghaziabad"], acs=(55,))
    assert run.tally["stored"] == 0 and db.query(PollingStation).count() == 0


class BlockedIndexedPage(FakeHttp):
    """Ghaziabad's indexed page refuses scripted requests; its fallback page works."""

    def __init__(self):
        self.urls = []

    def get_text(self, url, **kw):
        self.urls.append(url)
        if "ghaziabad.nic.in" in url:
            return "<html>Blocked site</html>"
        return super().get_text(url)


def test_fallback_page_is_used_when_the_indexed_page_refuses(db):
    http = BlockedIndexedPage()
    run = ss.load_up_polling_stations(db, http, districts=["Ghaziabad"], acs=(58,))
    assert run.tally["stored"] == 1
    assert any("s3waas" in u for u in http.urls)


def test_unknown_district_is_refused(db):
    with pytest.raises(LookupError, match="no polling-station page for Atlantis"):
        ss.load_up_polling_stations(db, FakeHttp(), districts=["Atlantis"])


def test_ceo_index_covers_all_75_districts_in_eci_spelling():
    index = parse_ceo_index((FX / "up_ceo_ps_list_index.html").read_text(encoding="utf-8"))
    assert len(index) == 75 and {"Bulandshahr", "Prayagraj", "Lucknow", "Varanasi"} <= set(index)


def test_final_index_covers_all_75_districts_in_eci_spelling():
    index = parse_ceo_index((FX / "up_ceo_ps_list_final_index.html").read_text(encoding="utf-8"))
    assert len(index) == 75
    assert {"Ambedkar Nagar", "Raebareli", "Pilibhit", "Gautam Buddha Nagar", "Sant Kabir Nagar",
            "Shrawasti", "Siddharthnagar", "Sonbhadra", "Varanasi", "Baghpat"} <= set(index)


def test_links_are_attributed_only_to_the_districts_acs():
    html = ('<table><tr><td>5</td><td>90- Agra Rural</td><td><a href="a.pdf">Details</a></td></tr>'
            '<tr><td>6</td><td>58-धौलाना (आंशिक)</td><td><a href="b.pdf">View</a></td></tr>'
            '<tr><td>7</td><td>Notice</td><td><a href="c.pdf">View</a></td></tr></table>')
    acs = {5: ["Nakur"], 58: ["Dholana", "धौलाना"], 86: ["Etmadpur"], 90: ["Agra Rural"], 207: ["Rasulabad"]}
    entries = parse_district_page(html + '<p>207-क्षेत्र पंचायत सादाबाद <a href="d.pdf">x</a></p>', "Agra",
                                  {86, 90}, page_url="https://x/", state_acs=acs)
    # "5" is a serial (and AC 5 is another district's); "58-धौलाना" is a split constituency named in
    # its label; "207-" is a station number, not AC 207 (whose name is absent)
    assert [(e.ac_number, e.url) for e in entries] == [(90, "https://x/a.pdf"), (58, "https://x/b.pdf")]


class TestHeaderLabels:
    def test_missing_labels_on_the_standard_grid_take_their_own_column(self):
        from app.extraction.parsers.ps_list_up import _fill_labels
        # Deoria: labels 8 and 10 not found; the rest sit in their own columns
        found = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: 7, 9: 9}
        assert _fill_labels(found, 10) == {n: n for n in range(1, 11)}

    def test_an_extra_serial_column_shifts_labels_not_positions(self):
        from app.extraction.parsers.ps_list_up import _fill_labels
        # Muradnagar: an unnumbered serial column first, label 8 missing
        found = {1: 2, 2: 3, 3: 4, 4: 5, 5: 6, 6: 7, 7: 8, 9: 10, 10: 11}
        assert _fill_labels(found, 11)[8] == 9


# -- attribution on the final lists' district pages (November 2026) ---------------------------
from app.services.state_stations import cache_path, candidates, edition_key  # noqa: E402
from app.sources.ceo_uttar_pradesh.ps_lists import (  # noqa: E402
    PsListEntry, document_url, fetchable_page,
)

STATE = {50: ["Chhaprouli", "छपरौली"], 51: ["Baraut", "बड़ौत"], 52: ["Baghpat", "बागपत"],
         266: ["Kursi"], 267: ["Ram Nagar", "राम नगर"], 291: ["Tulsipur", "तुलसीपुर"],
         292: ["Gainsari", "गैंसड़ी"], 3: ["Saharanpur Nagar"], 4: ["Saharanpur"]}


def _acs(html, acs, district="X", url="https://x.nic.in/p/"):
    return [(e.ac_number, e.url) for e in parse_district_page(html, district, set(acs), url, STATE)]


def test_the_links_own_text_wins_over_a_block_naming_every_ac():
    html = ('<p><a href="/a.pdf">50 – Chhaprouli</a> <a href="/b.pdf">51 – Baraut</a> '
            '<a href="/c.pdf">52 – Baghpat</a></p>')
    assert [n for n, _ in _acs(html, (50, 51, 52))] == [50, 51, 52]


def test_names_attribute_links_without_numbers():
    html = ('<li><a href="/t.pdf">तुलसीपुर (TULSIPUR)</a></li><li><a href="/g.pdf">गैन्सड़ी (GAINSADI)</a></li>'
            '<table><tr><td>2. Ramnagar</td><td><a href="/r.pdf">Click Here</a></td></tr>'
            '<tr><td>1. Kursi</td><td><a href="/k.pdf">Click Here</a></td></tr></table>')
    assert sorted(n for n, _ in _acs(html, (266, 267, 291, 292))) == [266, 267, 291, 292]


def test_the_longest_name_decides():
    html = '<li><a href="/n.pdf">Saharanpur Nagar</a></li><li><a href="/s.pdf">Saharanpur</a></li>'
    assert _acs(html, (3, 4)) == [(3, "https://x.nic.in/n.pdf"), (4, "https://x.nic.in/s.pdf")]


def test_google_drive_files_and_folders():
    assert document_url("https://drive.google.com/file/d/1VbHDj5nqLyrTOQ2YKPpDbJdMaZmf3TJr/view?usp=sharing") == \
        "https://drive.google.com/uc?export=download&id=1VbHDj5nqLyrTOQ2YKPpDbJdMaZmf3TJr"
    assert document_url("https://x.nic.in/notice/") is None
    assert fetchable_page("https://drive.google.com/drive/folders/14M7E_eB3POsx6FEHetD-6dw4dxk7_SlR") == \
        "https://drive.google.com/embeddedfolderview?id=14M7E_eB3POsx6FEHetD-6dw4dxk7_SlR"
    html = ('<a href="https://drive.google.com/file/d/1oMCjkhbkyrH_yxOJ3bBDcdi-jNaRXRW8/view?usp=drive_web">'
            '<div class="flip-entry-title">50 छपरौली.pdf</div></a>')
    assert _acs(html, (50, 51))[0][0] == 50


def test_only_the_newest_publication_is_tried():
    e = lambda month, n: PsListEntry("X", 50, "50", f"https://cdn.s3waas.gov.in/s3ab12cd34ef/uploads/{month}/{n}.pdf")
    drive = PsListEntry("X", 50, "50", "https://drive.google.com/uc?export=download&id=" + "a" * 25)
    picked = candidates([e("2026/07", 1), drive, e("2026/11", 2), e("2026/11", 3)])
    assert [edition_key(p.url) for p in picked] == ["2026/11", "2026/11", ""]


def test_an_older_list_is_tried_only_when_it_is_the_newest():
    e = lambda month: PsListEntry("Agra", 86, "86", f"https://cdn.s3waas.gov.in/s3ab12cd34ef/uploads/{month}/1.pdf")
    assert [edition_key(p.url) for p in candidates([e("2026/01")])] == ["2026/01"]
    assert [edition_key(p.url) for p in candidates([e("2026/01"), e("2026/11")])] == ["2026/11"]


def test_an_older_list_never_replaces_a_stored_one(db):
    entry = PsListEntry("Ghaziabad", 58, "58", "https://cdn.s3waas.gov.in/s3ab12cd34ef/uploads/2026/01/1.pdf")
    ac = ss.state_ac(db, "Uttar Pradesh", 58)
    repo.upsert_polling_station(db, ac=ac, part_number=1, edition="SIR-2026", source=ss.SOURCE_UP_PS_LIST,
                                source_url="https://x/uploads/2026/07/1.pdf", polling_station_name="kept")
    db.commit()
    assert ss.ingest_ac(db, FakeHttp(), ss.StationsRun(), "Ghaziabad", 58, [entry]) == "blocked"
    assert [s.polling_station_name for s in db.query(PollingStation)] == ["kept"]
    db.query(PollingStation).delete()
    db.commit()
    assert ss.ingest_ac(db, FakeHttp(), ss.StationsRun(), "Ghaziabad", 58, [entry]) == "stored"
    assert {s.list_month for s in db.query(PollingStation)} == {"2026/01"}


def test_storing_a_list_leaves_nothing_of_the_earlier_one(db):
    ac = ss.state_ac(db, "Uttar Pradesh", 58)
    for n in (1, 9999):          # number 1 is another station in the new list; 9999 is gone from it
        repo.upsert_polling_station(db, ac=ac, part_number=n, edition="SIR-2026", source=ss.SOURCE_UP_PS_LIST,
                                    source_url="https://old/uploads/2025/10/list.pdf", polling_station_name="old",
                                    part_name="old list only", elector_count=777)
    db.commit()
    run = ss.load_up_polling_stations(db, FakeHttp(), districts=["Ghaziabad"], acs=(58,))
    assert run.tally["stored"] == 1
    rows = db.query(PollingStation).filter(PollingStation.ac_id == ac.id).all()
    assert len(rows) == 145 and not [r for r in rows if r.part_name or "2025/10" in r.source_url]


def test_a_partial_list_is_not_the_constituency(db):
    from types import SimpleNamespace as N
    ac = ss.state_ac(db, "Uttar Pradesh", 58)
    e = repo.upsert_election(db, election_year=2022, election_type="VIDHAN_SABHA", state="Uttar Pradesh", source_url="u")
    repo.replace_results(db, election=e, ac_number=58, rows=[dict(part_number=i, source="x") for i in range(1, 369)])
    parsed = lambda a, b: N(rows=[N(number=i) for i in range(a, b)])
    entry = N(label="58 Dholana")
    assert ss._incomplete(db, ac, "Ghaziabad", entry, parsed(1, 24)).startswith("partial")
    assert ss._incomplete(db, ac, "Ghaziabad", entry, parsed(20, 400)).startswith("partial")   # first page missing
    assert ss._incomplete(db, ac, "Ghaziabad", entry, parsed(1, 370)) == ""
    assert ss._incomplete(db, ac, "Ghaziabad", N(label="58 Dholana (Part)"), parsed(1, 146)) == ""
    assert ss._incomplete(db, ac, "Hapur", entry, parsed(1, 146)) == ""


def test_cached_lists_are_named_by_url():
    a = cache_path("Agra", 87, "https://cdn.s3waas.gov.in/s3a/uploads/2026/07/1.pdf")
    b = cache_path("Agra", 87, "https://cdn.s3waas.gov.in/s3a/uploads/2026/11/2.pdf")
    assert a != b and a.name.startswith("AC87_")
