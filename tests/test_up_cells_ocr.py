"""Numbering rule and cell geometry of the cell-by-cell scan reader (no OCR engine needed)."""
from __future__ import annotations

import numpy as np
import pytest

from app.extraction.ocr import ps_list_up_cells as m


def test_misread_numbers_come_from_their_place():
    read = [1, 2, None, 4, 88, 6, 7, None, 9, 10]
    got = m.fill_numbers(read)
    assert [n for n, _ in got] == list(range(1, 11))
    assert [r for _, r in got] == [True, True, False, True, False, True, True, False, True, True]


def test_rows_before_the_first_number_never_go_below_one():
    assert [n for n, _ in m.fill_numbers([None, None, None, 2, 3, 4])] == [None, None, 1, 2, 3, 4]


def test_a_gap_in_the_list_is_kept_and_not_filled():
    # rows for 4..9 are missing from the scan: 3 is followed by 10, and nothing is invented
    assert [n for n, _ in m.fill_numbers([1, 2, 3, 10, 11, 12])] == [1, 2, 3, 10, 11, 12]
    assert [n for n, _ in m.fill_numbers([1, 2, 3, None, 10, 11, 12])] == [1, 2, 3, None, 10, 11, 12]


def test_nothing_read_means_nothing_numbered():
    assert m.fill_numbers([None, None]) == [(None, False), (None, False)]


def test_cells_of_a_bent_table_are_found():
    pytest.importorskip("cv2")
    g = np.full((1400, 1200), 245, np.uint8)
    xs, ys = [100, 250, 600, 1000], list(range(100, 1200, 70))
    for x in xs:                                            # vertical rules leaning 12 px over the page
        for y in range(ys[0], ys[-1]):
            c = x + int(12 * (y - 100) / 1100)
            g[y, c:c + 3] = 60
    for y in ys:
        g[y:y + 3, xs[0]:xs[-1] + 14] = 60
    cols = m.find_columns(m.find_cells(g))
    assert len(cols) == 3 and [len(c) for c in cols] == [len(ys) - 1] * 3


def test_a_row_whose_station_box_is_open_is_kept():
    stations = [(10, 100, 50, 40), (10, 180, 50, 40)]
    building = [(80, 100, 300, 40), (80, 140, 300, 40), (80, 180, 300, 40)]
    assert m.complete_rows(stations, building) == [(10, 100, 50, 40), (10, 140, 50, 40), (10, 180, 50, 40)]


def test_the_station_column_is_the_one_that_counts():
    assert m.sequence_score([41, 42, None, 44, 45]) == 3
    assert m.sequence_score([1, 2, 1, 4, 2, 1]) < 3
    assert m.sequence_score([None, None]) == 0


def test_several_areas_belong_to_one_station():
    areas = [(0, 100, 50, 30), (0, 130, 50, 30), (0, 160, 50, 30)]
    assert m._beside(areas, (0, 100, 40, 60)) == areas[:2]
    assert m._beside([(0, 0, 50, 400)], (0, 100, 40, 60)) == [(0, 0, 50, 400)]      # merged over several rows
