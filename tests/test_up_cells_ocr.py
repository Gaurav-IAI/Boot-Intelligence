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


def _glyph(d: int):
    v = np.zeros(10, np.float32)
    v[d] = 1
    return v


def _shapes():
    from app.extraction.ocr import digit_shapes
    return digit_shapes.Shapes([(_glyph(d), d) for d in range(10) for _ in range(8)])


def test_gap_rows_get_only_numbers_their_digits_show():
    boxes = [[_glyph(int(c)) for c in str(n)] for n in (10, 11, 13, 14, 15, 16)]
    boxes.insert(2, [])                                    # a row with no number of its own
    read = [10, 11, None, None, None, 15, 16]
    assert m.align_gaps(read, boxes, _shapes()) == [10, 11, None, 13, 14, 15, 16]


def test_digit_shapes_need_enough_agreeing_examples():
    from app.extraction.ocr import digit_shapes
    boxes = [[_glyph(int(c)) for c in str(n)] for n in range(10, 60)]
    assert digit_shapes.learn(boxes[:5], list(range(10, 15))) is None
    assert digit_shapes.learn(boxes, list(range(10, 60))).number(boxes[32])[0] == 42


def test_continuation_rows_join_the_station_above():
    row = dict(page=1, real=True, electors=None, confidence=.9, glyphs=[], locality="")
    raw = [dict(row, read=1, empty=False, building="प्रा वि", area="क"),
           dict(row, read=None, empty=True, building="", area="ख"),
           dict(row, read=2, empty=False, building="जू हा", area="ग")]
    kept = m.drop_continuations(raw)
    assert [r["read"] for r in kept] == [1, 2] and kept[0]["area"] == "क ख"


def test_a_lost_first_column_is_placed_by_the_others():
    place, widths = [0, 200, 600, 1000], [100, 250, 500, 250]
    found = m.place_columns([210.0, 610.0, 1010.0], [250.0, 500.0, 250.0], place, widths)
    assert found is not None and found[0] == [1, 2, 3]


def test_a_box_with_two_numbers_is_cut_between_them():
    gray = np.full((300, 200), 255, np.uint8)
    gray[40:70, 60:100] = gray[200:230, 60:100] = 0
    assert len(m.split_lines(gray, (10, 10, 180, 280))) == 2
    gray[200:230, 60:100] = 255
    assert len(m.split_lines(gray, (10, 10, 180, 280))) == 1


def test_columns_are_checked_by_what_their_boxes_say():
    school, size, village = "प्राथमिक विद्यालय कक्ष " * 6, "20 वर्ग मी0 " * 8, "रामपुर नगला "
    roles = dict(station=0, locality=None, building=1, area=None, electors=None)
    five = m.check_roles(dict(roles), ["", village, school, village, "सभी के लिए"], [80, 150, 500, 250, 150], 0)
    assert (five["locality"], five["building"], five["area"]) == (1, 2, 3)
    six = m.check_roles(dict(roles), ["", village, school, "1 1 1", village, "सभी के लिए"], [80, 150, 500, 40, 250, 150], 0)
    assert (six["building"], six["area"]) == (2, 4)
    ten = m.check_roles(dict(station=0, locality=1, building=2, area=3, electors=7),
                        ["", village, school, size, "हाँ", village, "सभी", "930", "2 किमी", "-"], [80] * 10, 0)
    assert (ten["building"], ten["area"]) == (2, 5)
