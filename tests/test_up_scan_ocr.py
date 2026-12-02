"""Geometry and column-role rules of the scanned UP list reader (no OCR engine needed)."""
from __future__ import annotations

import numpy as np

from app.extraction.ocr import ps_list_up_scan as m


def _profile(rules: list[int], width: int = 3400, level: float = 0.6, text: float = 0.08) -> np.ndarray:
    """A column-darkness profile: text plateaus everywhere, narrow peaks at the rules."""
    p = np.full(width, text)
    for x in rules:
        p[x - 2:x + 3] = level
    return p


TEN = [200, 350, 700, 1100, 1300, 1450, 1900, 2150, 2350, 2650, 3200]
FIVE = [150, 400, 1000, 1900, 2800, 3300]


def test_clean_rules_find_ten_and_five_column_grids():
    assert m.clean_rules(_profile(TEN)) == TEN
    assert m.clean_rules(_profile(FIVE)) == FIVE


def test_faint_rules_are_found_by_prominence():
    assert m.clean_rules(_profile(TEN, level=0.25, text=0.1)) == TEN


def test_a_spurious_narrow_column_is_refused():
    assert m.clean_rules(_profile(TEN[:5] + [TEN[4] + 40] + TEN[5:10])) is None


def test_template_takes_the_majority_column_count_and_fits_shifted_pages():
    geoms = [m.PageGeom(270, 0.0, [100, 200, 300], _profile(r)) for r in (TEN, TEN, [x + 6 for x in TEN], FIVE)]
    template = m.column_template(geoms)
    assert len(template) == 11
    page = _profile([x + 30 for x in TEN if x not in (700, 1900, 2350)])        # 3 rules missing, shifted
    fitted = m.fit_template(page, template)
    assert fitted is not None and abs(fitted[2] - 730) <= 6 and len(fitted) == 11


def test_a_page_the_template_does_not_fit_is_skipped():
    template = m.column_template([m.PageGeom(0, 0.0, [1, 2, 3], _profile(TEN))])
    assert m.fit_template(_profile([500, 2500]), template) is None


def test_roles_from_header_captions():
    final6 = ["मतदेय स्थल की संख्या", "मतदान केन्द्र की स्थिति (स्थान)", "मतदान केन्द्र की संख्या",
              "भवन जिसमें मतदेय स्थल स्थित है", "मतदान क्षेत्र", "सभी मतदाताओं के लिए"]
    assert m.roles_from_captions(final6) == dict(station=0, locality=1, building=3, area=4, electors=None)
    draft = ["क्रम", "मतदेय स्थल का परिक्षेत्र", "भवन जिसमें यह स्थित होगा", "क्षेत्रफल", "द्वार",
             "मतदान क्षेत्र", "सभी", "मतदाताओं की कुल संख्या", "दूरी", "अभ्युक्ति"]
    r = m.roles_from_captions(draft)
    assert (r["building"], r["electors"], r["locality"], r["area"]) == (2, 7, 1, 5)
    assert m.roles_from_captions(["", "स्थान", "", ""]) is None          # no building caption


def test_numbers_read_in_either_script():
    assert m.read_number("१२३") == 123 and m.read_number("8 7") == 87 and m.read_number("") is None
