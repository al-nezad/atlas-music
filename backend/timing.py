"""Timing agreement between LRCLIB candidates of the same song (PROTOCOL A6, Hard rule 0).

Lines are aligned by normalized text with a monotonic DP (fuzzy: token SequenceMatcher ratio >= 0.6), the
start-time differences are robustly summarised (median / MAD after outlier rejection), and word timing from
one candidate can be re-timed onto another candidate's lines (word offsets relative to their own line start,
clipped to the target line span). Nothing here invents timing: re-timed words keep their measured relative
positions, and the line timing always comes from the timing-trusted candidate.
"""

from __future__ import annotations

from difflib import SequenceMatcher

import numpy as np

from .normalize import norm

LINE_SIM = 0.6
AGREE_MEDIAN_MS = 250
AGREE_MAD_MS = 150
MAX_ALIGN_LINES = 400


def _tokens(line: dict) -> list[str]:
    return norm(line.get("text", "")).split()


def align_lines(a: list[dict], b: list[dict]) -> list[tuple[int, int]]:
    """Monotonic alignment of lines a[i] <-> b[j] maximising summed text similarity."""
    if not a or not b or len(a) > MAX_ALIGN_LINES or len(b) > MAX_ALIGN_LINES:
        return []
    ta, tb = [_tokens(x) for x in a], [_tokens(y) for y in b]
    n, m = len(ta), len(tb)
    sim = np.zeros((n, m))
    for i in range(n):
        for j in range(m):
            if ta[i] and tb[j]:
                sim[i, j] = SequenceMatcher(None, ta[i], tb[j], autojunk=False).ratio()
    dp = np.zeros((n + 1, m + 1))
    bt = np.zeros((n + 1, m + 1), dtype=np.int8)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            s = sim[i - 1, j - 1]
            diag = dp[i - 1, j - 1] + (s if s >= LINE_SIM else -1.0)
            up, left = dp[i - 1, j], dp[i, j - 1]
            if diag >= up and diag >= left:
                dp[i, j], bt[i, j] = diag, 2
            elif up >= left:
                dp[i, j], bt[i, j] = up, 0
            else:
                dp[i, j], bt[i, j] = left, 1
    pairs = []
    i, j = n, m
    while i > 0 and j > 0:
        k = bt[i, j]
        if k == 2:
            if sim[i - 1, j - 1] >= LINE_SIM:
                pairs.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif k == 0:
            i -= 1
        else:
            j -= 1
    pairs.reverse()
    return pairs


def timing_agreement(base: list[dict], other: list[dict]) -> tuple[list[tuple[int, int]], float, float] | None:
    """(pairs kept, median delta ms = other - base, MAD ms) or None if too few lines align."""
    pairs = align_lines(base, other)
    if len(pairs) < max(3, len(base) // 2):
        return None
    d = np.array([other[j]["start_ms"] - base[i]["start_ms"] for i, j in pairs], dtype=float)
    med = float(np.median(d))
    mad = float(np.median(np.abs(d - med)))
    keep = np.abs(d - med) <= max(3 * 1.4826 * mad, 300.0)  # drop mis-aligned repeats (chorus)
    pairs = [p for p, k in zip(pairs, keep) if k]
    d = d[keep]
    med = float(np.median(d))
    return pairs, med, float(np.median(np.abs(d - med)))


def agrees(med_ms: float, mad_ms: float) -> bool:
    return abs(med_ms) <= AGREE_MEDIAN_MS and mad_ms <= AGREE_MAD_MS


def consistent(mad_ms: float) -> bool:
    return mad_ms <= AGREE_MAD_MS


def retime_words(base: list[dict], words_src: list[dict], pairs: list[tuple[int, int]]) -> list[dict] | None:
    """Base lines (timing kept) with words taken from words_src's aligned lines, shifted by each line's own
    start and clipped to the base line span. None unless every base line gets words."""
    by_base = dict(pairs)
    out = []
    for i, line in enumerate(base):
        j = by_base.get(i)
        if j is None or not words_src[j].get("words"):
            return None
        src = words_src[j]
        start, end = int(line["start_ms"]), int(line["end_ms"])
        starts = [min(end, max(start, start + int(w["start_ms"]) - int(src["start_ms"]))) for w in src["words"]]
        for k in range(1, len(starts)):
            starts[k] = max(starts[k], starts[k - 1])
        words = []
        for k, w in enumerate(src["words"]):
            we = starts[k + 1] if k + 1 < len(starts) else end
            words.append({"id": k, "text": w["text"], "start_ms": starts[k], "end_ms": max(we, starts[k])})
        out.append({"id": i, "text": line["text"], "start_ms": start, "end_ms": end, "words": words})
    return out
