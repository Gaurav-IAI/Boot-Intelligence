"""Read a UP Form 20 workbook with the help of the constituency's official totals.

The hand-made workbooks that defeat `form20_up_xls` still hold the booth table; what is unclear
is which columns are votes and which rows are booths. The ECI statistical report gives every
candidate's official total (general votes, without postal), so the booth table is found as the
set of rows whose columns add up to those totals. Every number stored is still read from the
official workbook; the totals only identify it, and confirm it.

Accepted only when the three biggest candidates' columns match their official totals exactly, or
all three within 2%, and at least 80% of the candidates have a column. A booth row reconciles
(`sum_matches_total`) only when the row itself also prints the sum of its votes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import krutidev
from .form20_2012 import BoothResult
from .form20_up_xls import Candidate, KRUTIDEV_MAX_VOWEL_SHARE, UpForm20Result, _num, _open_book, _text, _vowel_share

PARSER_NAME = "form20_up_guided"
PARSER_VERSION = "1.0.0"
MIN_ROWS = 100
TOP_TOLERANCE = 0.02
MIN_CANDIDATE_SHARE = 0.8
_NUMBER = re.compile(r"\s*0*(\d{1,4})")
_TOTAL = re.compile(r"(?i)total|grand|postal|round|योग|कुल|डाक|dqy|;ksx")


@dataclass(frozen=True)
class OfficialCandidate:
    name: str
    party: str | None
    votes: int

    @property
    def is_nota(self) -> bool:
        n = self.name.upper()
        return "NOTA" in n.split() or n.startswith("NONE OF")


def _numbering(nums: list[int]) -> bool:
    return len(nums) >= 6 and sum(b == a + 1 for a, b in zip(nums, nums[1:])) >= 0.8 * (len(nums) - 1)


def station_rows(rows: list[list], pc: int, min_numbers: int) -> list[tuple[int, list, int]]:
    """(row index, row, station number) of rows that can be booths: a number in column `pc`, enough
    numbers beside it, no total/round/postal label, and not the "1 2 3 ..." row under the header."""
    out = []
    for i, r in enumerate(rows):
        t = _text(r[pc])
        m = _NUMBER.match(t)
        nums = [n for v in r if (n := _num(v)) is not None]
        if not m or int(m.group(1)) == 0 or len(t) > 14 or len(nums) < min_numbers or _numbering(nums):
            continue
        if any(_TOTAL.search(s) for v in r if _num(v) is None and 0 < len(s := _text(v)) < 40):
            continue
        out.append((i, r, int(m.group(1))))
    return out


def drop_running_totals(cand: list[tuple], cols: list[int]) -> list[tuple]:
    """Leave out unlabelled subtotal rows: equal, in every column, to the rows since the last
    subtotal or to all rows so far."""
    keep, seg, everything, n = [], [0] * len(cols), [0] * len(cols), 0
    for x in cand:
        v = [_num(x[1][j]) or 0 for j in cols]
        if n > 1 and sum(v) > 0 and v in (seg, everything):
            seg, n = [0] * len(cols), 0
            continue
        keep.append(x)
        seg = [a + b for a, b in zip(seg, v)]
        everything = [a + b for a, b in zip(everything, v)]
        n += 1
    return keep


def _match(sums: list[int], pc: int, official: list[OfficialCandidate]) -> dict[int, int]:
    """candidate index -> column, biggest candidates first: the column whose sum equals the total,
    else the nearest within 2% (or 15 votes for a small one)."""
    out: dict[int, int] = {}
    order = sorted(range(len(official)), key=lambda i: -official[i].votes)
    for exact in (True, False):
        for i in order:
            v = official[i].votes
            if i in out or v <= 0:
                continue
            free = [j for j in range(len(sums)) if j != pc and j not in out.values() and sums[j] > 0]
            if not free:
                continue
            j = min(free, key=lambda j: abs(sums[j] - v))
            if abs(sums[j] - v) <= (0 if exact else max(TOP_TOLERANCE * v, 15)):
                out[i] = j
    return out


def _try(sh, pc: int, official: list[OfficialCandidate]):
    rows = [sh.row_values(r) for r in range(sh.nrows)]
    cand = station_rows(rows, pc, min(6, len(official) // 2 + 2))
    if len(cand) < MIN_ROWS:
        return None
    busy = [j for j in range(sh.ncols) if j != pc
            and sum((_num(x[1][j]) or 0) > 0 for x in cand) > 0.3 * len(cand)]
    cand = drop_running_totals(cand, busy)
    sums = [sum(_num(x[1][j]) or 0 for x in cand) for j in range(sh.ncols)]
    found = _match(sums, pc, official)
    ranked = sorted((i for i, c in enumerate(official) if not c.is_nota), key=lambda i: -official[i].votes)
    if any(i not in found for i in ranked[:3]):
        return None
    wanted = sum(c.votes > 0 for c in official)
    if len(found) < MIN_CANDIDATE_SHARE * wanted or len({x[2] for x in cand}) < 0.75 * len(cand):
        return None
    exact = sum(sums[j] == official[i].votes for i, j in found.items())
    off = sum(abs(sums[found[i]] - official[i].votes) for i in ranked[:3]) / max(sum(official[i].votes for i in ranked[:3]), 1)
    return (exact, -off, len(cand)), pc, cand, found, off


def parse_form20_guided(path: Path, ac_number: int, year: int, official: list[OfficialCandidate]) -> UpForm20Result | None:
    """The booth table whose columns add up to the official totals, or None."""
    best = None
    for sh in _open_book(path).sheets():
        for pc in range(min(6, sh.ncols)):
            got = _try(sh, pc, official)
            if got and (best is None or got[0] > best[0][0]):
                best = (got, sh)
    if best is None:
        return None
    (score, pc, cand, found, off), sh = best
    res = UpForm20Result(ac_number=ac_number, election_year=year, page_count=1)
    order = sorted(found.items(), key=lambda x: x[1])                # printed column order
    votes_at = [(i, j) for i, j in order if not official[i].is_nota]
    nota = next((j for i, j in order if official[i].is_nota), None)
    sums = {i: sum(_num(x[1][j]) or 0 for x in cand) for i, j in votes_at}

    def named(i: int) -> bool:
        """An inexact column carries a name only when no other candidate's total is as near."""
        s = sums[i]
        return s == official[i].votes or not any(
            k != i and abs(c.votes - s) <= max(TOP_TOLERANCE * c.votes, 15) for k, c in enumerate(official))
    res.candidates = [Candidate(official[i].name, official[i].party) if named(i) else Candidate(f"Candidate {n}", None)
                      for n, (i, _) in enumerate(votes_at, start=1)]
    res.candidate_column_count = len(votes_at)
    res.layout.update(kind="guided", sheet=sh.name, ps_col=pc, vote_cols=[j for _, j in votes_at], nota_col=nota,
                      exact_candidates=score[0], matched=len(found), top3_off=round(off, 5))
    name_col = next((j for j in (pc + 1, pc + 2, pc - 1) if 0 <= j < sh.ncols and sum(
        _num(x[1][j]) is None and len(_text(x[1][j])) > 3 for x in cand) > 0.6 * len(cand)), None)
    names = [_text(x[1][name_col]) if name_col is not None else "" for x in cand]
    hindi = any("ऀ" <= ch <= "ॿ" for n in names[:20] for ch in n)
    kruti = name_col is not None and not hindi and _vowel_share(names) < KRUTIDEV_MAX_VOWEL_SHARE
    used = {j for _, j in order} | {pc}
    for (i, r, part), raw in zip(cand, names):
        cells = [_num(r[j]) for _, j in votes_at]
        votes = [v for v in cells if v is not None]
        nv = _num(r[nota]) if nota is not None else None
        total = sum(votes)
        printed = {_num(v) for j, v in enumerate(r) if j not in used}
        ok = len(votes) == len(cells) and total > 0 and (total in printed or (nv is not None and total + nv in printed))
        name, conf = krutidev.convert_with_confidence(raw) if kruti else (raw, 1.0)
        res.booths.append(BoothResult(
            part_number=part, polling_station_name=name or None, polling_station_name_raw=raw or None,
            candidate_votes=votes, total_valid_votes=total if ok else None, tendered_votes=None, total_votes=None,
            sum_matches_total=ok, source_page=i + 1, confidence=conf, nota_votes=nv))
    wanted = sum(c.votes > 0 for c in official)
    res.warnings.append(f"read with the official totals: {score[0]} of {wanted} candidates add up exactly, "
                        f"top three differ by {off:.2%}")
    return res
