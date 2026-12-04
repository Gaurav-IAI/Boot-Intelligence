"""Reading a Form 20 workbook with the official totals' help, and the official-total rule."""
from __future__ import annotations

import random

from openpyxl import Workbook

from app.analytics.intelligence import form20_row_check
from app.extraction.parsers.form20_up_guided import OfficialCandidate, parse_form20_guided
from app.services.state_results import _off_by

RND = random.Random(5)
VOTES = [[RND.randint(150, 400), RND.randint(80, 200), RND.randint(20, 90), RND.randint(0, 9)] for _ in range(130)]
TOTALS = [sum(v[i] for v in VOTES) for i in range(4)]
OFFICIAL = [OfficialCandidate("B", "SP", TOTALS[1]), OfficialCandidate("A", "BJP", TOTALS[0]),
            OfficialCandidate("C", "BSP", TOTALS[2]), OfficialCandidate("NOTA", "NOTA", TOTALS[3])]


def _book(tmp_path, rows):
    wb = Workbook()
    for r in rows:
        wb.active.append(r)
    path = tmp_path / "f.xlsx"
    wb.save(path)
    return path


def _rows(printed=True):
    out = [["Form 20"], list(range(1, 9))]                                # the column-number row
    seg = [0] * 4
    for i, v in enumerate(VOTES, start=1):
        out.append([i, f"School {i}", 900, v[0], v[1], v[2], v[3], sum(v) if printed else ""])
        seg = [a + b for a, b in zip(seg, v)]
        if i % 20 == 0:
            out.append([i // 20, "dqy ;ksx", "", *seg, sum(seg)])         # a round's total, labelled in Kruti Dev
            seg = [0] * 4
    return out


def test_booths_are_found_by_the_official_totals(tmp_path):
    r = parse_form20_guided(_book(tmp_path, _rows()), 5, 2022, OFFICIAL)
    assert len(r.booths) == 130 and r.booths_with_matching_sum == 130
    assert [c.name for c in r.candidates] == ["A", "B", "C"]              # printed order, official names
    assert r.booths[0].candidate_votes == VOTES[0][:3] and r.booths[0].nota_votes == VOTES[0][3]


def test_rows_without_their_own_printed_total_are_not_verified(tmp_path):
    r = parse_form20_guided(_book(tmp_path, _rows(printed=False)), 5, 2022, OFFICIAL)
    assert len(r.booths) == 130 and r.booths_with_matching_sum == 0
    assert all(b.total_valid_votes is None for b in r.booths)


def test_another_constituencys_sheet_is_refused(tmp_path):
    other = [OfficialCandidate(c.name, c.party, c.votes * 2) for c in OFFICIAL]
    assert parse_form20_guided(_book(tmp_path, _rows()), 5, 2022, other) is None


def test_a_sheet_that_disagrees_with_the_official_result_is_never_verified():
    assert form20_row_check([5, 3], 8)[0] == "ok"
    assert form20_row_check([5, 3], 8, ac_check="ok")[0] == "ok"
    assert form20_row_check([5, 3], 8, ac_check="mismatch")[0] == "check_failed"
    assert _off_by([v[:3] for v in VOTES], OFFICIAL) == 0
    assert _off_by([v[:3] for v in VOTES] * 2, OFFICIAL) == 1.0           # counted twice
