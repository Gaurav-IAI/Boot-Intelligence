"""Read a list's station numbers from the shapes of its own digits (free: OpenCV only).

Tesseract misses many short printed numbers in small boxes. A list prints all its numbers in one
font, so the numbers Tesseract read that also fit the list's sequence teach the digit shapes, and
every box is then read by nearest shape. Where a faint list gives too few such numbers, a small set of
digits from lists that read well (`digit_bank.npz`: pictures of single printed digits, nothing else)
gives the first readings; the list's own digits then take over.
"""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
from pathlib import Path

import numpy as np

SIZE = (16, 24)              # (width, height) every digit is brought to
MIN_EXAMPLES = 60            # labelled digits needed before the shapes are trusted
MIN_AGREEMENT = 0.85         # share of held-back labelled digits that must be read right


def _ink(cell: np.ndarray) -> np.ndarray:
    import cv2
    g = cv2.resize(cell, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    _, ink = cv2.threshold(cv2.GaussianBlur(g, (3, 3), 0), 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    return ink


def glyphs(cell: np.ndarray) -> list[np.ndarray]:
    """The digit pictures in a number box, left to right ([] when there are none or too many)."""
    import cv2
    if cell.size == 0 or min(cell.shape) < 12 or int(cell.max()) - int(cell.min()) < 40:
        return []
    ink = _ink(cell)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
    height, width = ink.shape
    parts = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        edge = x <= 2 or y <= 2 or x + w >= width - 2 or y + h >= height - 2
        if h < 16 or area < 40 or w > 4 * h or h > 90 or (edge and (w > 0.4 * width or h > 0.8 * height or w < 10)):
            continue
        parts.append((x, y, w, h, i))
    if not parts:
        return []
    tall = float(np.median(sorted((p[3] for p in parts), reverse=True)[:3]))
    parts = [p for p in parts if p[3] >= 0.6 * tall]
    # one line of digits only: those level with the tallest
    ref = max(parts, key=lambda p: p[3])
    parts = sorted(p for p in parts if abs((p[1] + p[3] / 2) - (ref[1] + ref[3] / 2)) < 0.5 * tall)
    out = []
    for x, y, w, h, i in parts:
        piece = np.where(labels[y:y + h, x:x + w] == i, 255, 0).astype(np.uint8)
        k = max(1, round(w / (0.62 * h))) if w > 0.95 * h else 1          # digits that touch
        for j in range(k):
            part = piece[:, w * j // k:w * (j + 1) // k]
            ys, xs = np.where(part)
            if len(xs) < 20:
                return []
            part = part[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
            out.append(_normal(part))
    return out if len(out) <= 4 else []


def _normal(part: np.ndarray) -> np.ndarray:
    """A digit brought to SIZE with its proportions kept (a 1 stays narrow), as a unit vector."""
    import cv2
    w, h = SIZE
    nw = max(2, min(w, round(part.shape[1] * h / part.shape[0])))
    small = cv2.resize(part, (nw, h), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((h, w), np.float32)
    left = (w - nw) // 2
    canvas[:, left:left + nw] = small
    v = cv2.GaussianBlur(canvas, (3, 3), 0).ravel()
    v -= v.mean()
    return v / (np.linalg.norm(v) + 1e-6)


class Shapes:
    """Nearest-shape reader for one list's digits."""

    def __init__(self, examples: list[tuple[np.ndarray, int]]):
        self.x = np.array([v for v, _ in examples], np.float32)
        self.y = np.array([d for _, d in examples])

    def digit(self, v: np.ndarray, skip: int | None = None) -> tuple[int, float]:
        sim = self.x @ v
        if skip is not None:
            sim[skip] = -1
        top = np.argsort(-sim)[:7]
        votes: Counter = Counter()
        for i in top:
            votes[int(self.y[i])] += max(float(sim[i]), 0.0)
        d, score = votes.most_common(1)[0]
        return d, score / (sum(votes.values()) + 1e-6) * max(float(sim[top[0]]), 0.0)

    def agreement(self) -> float:
        idx = range(0, len(self.y), max(1, len(self.y) // 300))
        return sum(self.digit(self.x[i], skip=i)[0] == self.y[i] for i in idx) / len(idx)

    def likeness(self, digits: list[np.ndarray], number: int) -> float | None:
        """How much the digits look like the number (above 0: more like it than not); None when
        they cannot be it."""
        text = str(number)
        if len(digits) == len(text) + 1:             # one stray mark beside the number
            tries = [self.likeness(digits[:k] + digits[k + 1:], number) for k in range(len(digits))]
            return max((t for t in tries if t is not None), default=None)
        if len(text) != len(digits):
            return None
        out = []
        for v, d in zip(digits, text):
            own, other = self.y == int(d), self.y != int(d)
            if not own.any() or not other.any():
                return None
            sim = self.x @ v
            out.append(float(np.sort(sim[own])[-5:].mean() - np.sort(sim[other])[-5:].mean()))
        return min(out)

    def number(self, digits: list[np.ndarray]) -> tuple[int | None, float]:
        if not digits:
            return None, 0.0
        read = [self.digit(v) for v in digits]
        n = int("".join(str(d) for d, _ in read))
        return (n or None), min(c for _, c in read)


def learn(boxes: list[list[np.ndarray]], numbers: list[int | None]) -> Shapes | None:
    """Shapes from the boxes whose number is known; None when they are too few or do not agree."""
    examples = [(v, int(d)) for g, n in zip(boxes, numbers) if n and len(str(n)) == len(g)
                for v, d in zip(g, str(n))]
    if len(examples) < MIN_EXAMPLES or len({d for _, d in examples}) < 8:
        return None
    shapes = Shapes(examples)
    return shapes if shapes.agreement() >= MIN_AGREEMENT else None


@lru_cache(maxsize=1)
def bank() -> Shapes | None:
    """The shapes a list starts from when it cannot teach its own."""
    at = Path(__file__).with_name("digit_bank.npz")
    if not at.exists():
        return None
    with np.load(at) as d:
        x = d["x"].astype(np.float32)
        x /= np.linalg.norm(x, axis=1, keepdims=True) + 1e-6
        return Shapes(list(zip(x, (int(v) for v in d["y"]))))
