"""UP Form 20 layouts added in form20_up_xls 1.3.0, each modelled on a real CEO workbook.

Workbooks are built in memory (openpyxl), so each test states exactly the layout it covers:
- no candidates' total column: votes reconcile with the printed turnout total (2012 Moradabad)
- a broken "Total Votes Secured" column, NOTA printed alone (2017 AC 321)
- an unfilled NOTA block, blank on every row (2017 AC 80)
- a trailing candidate block without its "Votes Secured" label (2017 AC 55)
- the station number after Sl.No and AC No columns (2012 AC 132), or after the name (2012 AC 266)
- no station names at all, with a column-numbering row and zero padding (2017 AC 163)
plus the gate against one counting round's sheet, and the pager's link rebuilding.
"""
from __future__ import annotations

import random
from pathlib import Path

import pytest
from openpyxl import Workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.database import repositories as repo
from app.database.models import Base, ElectionResult, SourceFetch
from app.extraction.parsers.form20_up_xls import parse_form20_up
from app.services import state_results as sr
from app.sources.ceo_uttar_pradesh.client import Form20Entry, rebuild_from_sibling

PARTIES = ["BJP", "SP", "BSP", "INC"]


def _save(tmp_path: Path, sheets: dict[str, list[list]], name: str = "f20.xlsx") -> Path:
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for r in rows:
            ws.append(r)
    path = tmp_path / name
    wb.save(path)
    return path


def _votes(n_rows: int, n_cands: int, seed: int = 1) -> list[list[int]]:
    rnd = random.Random(seed)
    return [[rnd.randint(0, 300) for _ in range(n_cands)] for _ in range(n_rows)]


def _english(ac: int, votes, *, total="sum", lone_nota=None, nota_block=None, label_last=True,
             secured="Votes Secured"):
    """The English triplet layout. total: "sum" (correct), "broken" (wrong numbers) or None
    (no column). lone_nota: NOTA votes per row printed in a single column. nota_block: a NOTA
    triplet block left blank. label_last=False drops the last block's "Votes Secured" label."""
    n = len(votes[0])
    top = ["AC No.", "Polling Station", "", "Total No. of Electors", "Voters Turnout", "", "", "",
           "No. of voters identified", "No. of Tendered"]
    sub = ["", "No.", "Name", "", "Male", "Female", "Other", "Total", "", ""]
    for k in range(n):
        top += [f"Candidate Person {k + 1}", "", ""]
        sub += ["S.No.", "Party Affiliation", secured if (label_last or k < n - 1) else ""]
    if nota_block:
        top += ["None of the Above", "", ""]
        sub += ["S.No.", "", secured]
    if lone_nota is not None:
        top += ["NOTA"]
        sub += [""]
    if total:
        top += ["Total Votes Secured"]
        sub += [""]
    rows = [[f"{ac}-Somewhere Assembly"], ["UTTAR PRADESH"], top, sub]
    for i, v in enumerate(votes, start=1):
        nota = lone_nota[i - 1] if lone_nota is not None else 0
        turnout = sum(v) + nota
        row = [ac, i, f"Primary School Village {i}", turnout + 200, turnout // 2, turnout - turnout // 2, 0,
               turnout, turnout - 5, 0]
        for k, x in enumerate(v):
            row += [k + 1, PARTIES[k % 4], x]
        if nota_block:
            row += ["", "", ""]
        if lone_nota is not None:
            row += [nota]
        if total == "sum":
            row += [sum(v)]
        elif total == "broken":
            row += [sum(v) * 3 + 7]
        rows.append(row)
    return rows


class TestTotals:
    def test_no_total_column_reconciles_with_turnout(self, tmp_path):
        votes = _votes(30, 4)
        rows = _english(25, votes, total=None, secured="Voters Secured")
        r = parse_form20_up(_save(tmp_path, {"25-Kanth": rows}), 25, 2012)
        assert len(r.booths) == 30 and r.booths_with_matching_sum == 30
        assert r.booths[0].total_valid_votes == sum(votes[0])
        assert any("turnout total" in w for w in r.warnings)

    def test_broken_printed_total_with_lone_nota_uses_turnout(self, tmp_path):
        votes = _votes(30, 4, seed=2)
        nota = [i % 7 for i in range(30)]
        rows = _english(321, votes, total="broken", lone_nota=nota)
        r = parse_form20_up(_save(tmp_path, {"ECI Format": rows}), 321, 2017)
        assert r.layout["kind"] == "english-triplets" and r.layout["total_is_turnout"]
        assert r.booths_with_matching_sum == 30
        b = r.booths[3]
        assert b.nota_votes == nota[3] and b.total_valid_votes == sum(votes[3])
        assert any("matches only 0% of rows" in w for w in r.warnings)

    def test_printed_total_kept_when_it_reconciles(self, tmp_path):
        rows = _english(86, _votes(30, 4, seed=3))
        r = parse_form20_up(_save(tmp_path, {"86": rows}), 86, 2017)
        assert r.booths_with_matching_sum == 30 and not r.layout.get("total_is_turnout")

    def test_inconsistent_sheet_is_not_rescued(self, tmp_path):
        votes = _votes(30, 4, seed=4)
        rows = _english(331, votes, total="broken")
        for row in rows[4:]:
            row[7] += 11                      # turnout disagrees too: the sheet contradicts itself
        r = parse_form20_up(_save(tmp_path, {"ECI": rows}), 331, 2017)
        assert r.booths_with_matching_sum == 0


class TestVoteColumns:
    def test_unfilled_nota_block_is_ignored(self, tmp_path):
        rows = _english(80, _votes(30, 4, seed=5), nota_block=True)
        r = parse_form20_up(_save(tmp_path, {"ECI": rows}), 80, 2017)
        assert r.booths_with_matching_sum == 30 and r.candidate_column_count == 4
        assert any("blank on every row" in w for w in r.warnings)

    def test_last_block_without_label_is_found(self, tmp_path):
        rows = _english(55, _votes(30, 5, seed=6), label_last=False)
        r = parse_form20_up(_save(tmp_path, {"55-ok": rows}), 55, 2017)
        assert r.candidate_column_count == 5 and r.booths_with_matching_sum == 30
        # (a plain reading that does not need the missing label is preferred when it ties)


def _structural(rows_votes, *, lead: list, name_first=False):
    """A retyped sheet: lead columns, then station no. and name (or name then PS_NO), turnout
    total, candidates, valid-votes total."""
    hdr = lead + (["Name of Polling Station", "PS_NO"] if name_first else ["PS No.", "Polling Station Name"]) \
        + ["Total No. of Voters", "Male", "Female", "Voters Turnout Total"] + [f"Cand {k}" for k in range(len(rows_votes[0]))] \
        + ["Total Valid Votes"]
    out = [["FORM 20"], ["FINAL RESULT SHEET"], hdr]
    for i, v in enumerate(rows_votes, start=1):
        station = [f"Prathamik Vidyalaya {i}", i] if name_first else [i, f"Prathamik Vidyalaya {i}"]
        lead_vals = [i if x == "Sl. No." else 132 for x in lead]
        out.append(lead_vals + station + [sum(v) + 300, sum(v) // 2, sum(v) - sum(v) // 2, sum(v)]
                   + v + [sum(v)])
    return out


class TestStationColumns:
    def test_station_number_after_serial_and_ac_columns(self, tmp_path):
        rows = _structural(_votes(30, 5, seed=7), lead=["Sl. No.", "AC No.", ""])
        for r in rows[3:]:
            r[2] = ""                                     # an empty spacer column, as in the A05 sheets
        r = parse_form20_up(_save(tmp_path, {"A05": rows}), 132, 2012)
        assert len(r.booths) == 30 and r.booths_with_matching_sum == 30
        assert r.layout["ps_col"] == 3

    def test_name_before_station_number(self, tmp_path):
        rows = _structural(_votes(30, 5, seed=8), lead=["Sl. No.", "AC No."], name_first=True)
        r = parse_form20_up(_save(tmp_path, {"266": rows}), 132, 2012)
        assert r.booths_with_matching_sum == 30
        assert r.booths[0].polling_station_name == "Prathamik Vidyalaya 1"

    def test_widened_search_still_refuses_another_acs_sheet(self, tmp_path):
        rows = _structural(_votes(30, 5, seed=9), lead=["Sl. No.", "AC No.", ""])
        r = parse_form20_up(_save(tmp_path, {"A05": rows}), 133, 2012)      # the sheet is AC 132's
        assert not r.booths and any("belongs to AC 132" in w for w in r.warnings)


def _nameless(n_rows: int, seed: int = 10):
    votes = _votes(n_rows, 6, seed=seed)
    out = [["Form 20"], ["163-Somewhere"], ["PS No"] + [f"Cand {k}" for k in range(6)] + ["Valid", "Rejected", "Total"],
           list(range(1, 11))]                           # the column-numbering row
    for i, v in enumerate(votes, start=1):
        out.append([i] + v + [sum(v), 0, sum(v)])
    out += [[0] * 10 for _ in range(20)]                # formula padding
    return out


class TestNamelessSheets:
    def test_whole_list_without_names_is_read(self, tmp_path):
        r = parse_form20_up(_save(tmp_path, {"Form 20 final": _nameless(80)}), 163, 2017)
        assert len(r.booths) == 80 and r.booths_with_matching_sum == 80
        assert r.booths[0].part_number == 1 and r.booths[0].candidate_votes[0] != 2   # not the numbering row
        assert any("no polling-station names" in w for w in r.warnings)

    def test_one_rounds_sheet_is_not_a_nameless_list(self, tmp_path):
        r = parse_form20_up(_save(tmp_path, {"R1": _nameless(14)}), 163, 2017)
        assert not r.booths


# --------------------------------------------------------------------------
@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "raw_dir", tmp_path)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        st = repo.upsert_state(s, state_code="S24", state_name="Uttar Pradesh", state_name_local=None,
                               state_type="ST", external_id=23, source="eci_gateway_api", source_url="u")
        d = repo.upsert_district(s, state=st, district_code="S2401", district_number=1, district_name="Agra",
                                 district_name_local=None, source="eci_gateway_api", source_url="u")
        repo.upsert_ac(s, district=d, ac_number=163, ac_name="AC 163", source="eci_gateway_api")
        s.commit()
        yield s


class _Http:
    def __init__(self, path: Path):
        self.path = path

    def get_xls(self, url, **kw):
        return self.path.read_bytes()


class TestGate:
    def test_a_rounds_sheet_is_blocked_and_earlier_rows_withdrawn(self, db, tmp_path):
        # rows an earlier parser version stored from a round sheet
        election = repo.upsert_election(db, election_year=2017, election_type="VIDHAN_SABHA",
                                        state="Uttar Pradesh", source_url="u")
        repo.replace_results(db, election=election, ac_number=163, rows=[
            dict(part_number=i, source=sr.SOURCE_UP_FORM20, total_valid_votes=1) for i in range(1, 15)])
        db.commit()
        rows = _english(163, _votes(14, 4, seed=11))
        src = _save(tmp_path, {"R1": rows}, name="round.xlsx")
        entry = Form20Entry(ac_number=163, ac_label="163-X", url="https://h/rollpdf/Form20_17/163.xlsx")
        run = sr.ResultsRun("Uttar Pradesh")
        status = sr.ingest_up(db, _Http(src), run, code="S24", year=2017, entry=entry)
        assert status == "blocked"
        assert db.query(ElectionResult).count() == 0
        note = db.query(SourceFetch.note).filter(SourceFetch.note.like("%status=blocked%")).scalar()
        assert "status=blocked:partial" in note
        assert any("14 row(s) stored by an earlier parser version removed" in w for w in run.warnings)


class TestPagerLinks:
    def test_link_rebuilt_from_sibling_naming(self):
        sib = [Form20Entry(263, "263-Allahabad South", "https://h/rollpdf/Form20_22/AC263.xlsx")]
        e = rebuild_from_sibling(Form20Entry(264, "264-Bara", "https://h/rollpdf/Form20_12/264.xls"), sib)
        assert e.url == "https://h/rollpdf/Form20_22/AC264.xlsx" and "rebuilt" in e.ac_label

    def test_no_sibling_no_link(self):
        assert rebuild_from_sibling(Form20Entry(264, "264", "https://h/Form20_12/264.xls"), []) is None
