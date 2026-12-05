"""Lyrics template: what the vocal track should look like if the LRC timing were exact.

Per line (lyric time, seconds): start, a *confident sung* span (the first part of the line, where singing is
almost certain), an estimated sung end, and the *confident gap* before the line (where no singing is
expected). Line_synced LRC carries no sung length, so it is estimated from the word count (or, without text,
from the line span) and only the confident parts carry weight; the uncertain tail carries none.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import numpy as np

SYL_S = 0.36            # ~seconds per word when estimating the sung length of a line
MAX_SUNG_S = 8.0
GAP_PAD_S = 0.35        # do not claim silence this close to an estimated sung end
PRE_PAD_S = 0.25        # ... or this close before a line start
INTRO_GAP_S = 3.0       # silence expected before the first line (up to)


@dataclass
class Template:
    starts: np.ndarray            # line starts (s, lyric time)
    ends: np.ndarray              # line ends (next start / given end)
    sung_end: np.ndarray          # estimated end of singing
    conf_end: np.ndarray          # end of the confident sung part
    gap_lo: np.ndarray            # confident pre-line gap [gap_lo, gap_hi] (gap_hi <= gap_lo: none)
    gap_hi: np.ndarray
    gap_before: np.ndarray        # silence before the line (s), large for the first line
    word_starts: list = field(default_factory=list)
    has_words: bool = False
    texts: list = field(default_factory=list)   # lyric text per line (phonetic evidence); may be empty
    src: np.ndarray | None = None               # decoys: index of the real line each row comes from

    @property
    def n(self) -> int:
        return int(self.starts.size)


def _n_words(text: str | None) -> int | None:
    if not text:
        return None
    return max(1, len(re.findall(r"[\w']+", text)))


def build_template(lines=None, *, starts_ms=None, ends_ms=None, texts=None, word_starts_ms=None) -> Template:
    """From lyrics.loaded-style lines ({start_ms, end_ms, text, words}) or from raw starts/ends (ms)."""
    words: list = []
    if lines is not None:
        timed = [l for l in lines if isinstance(l.get("start_ms"), (int, float))]
        timed.sort(key=lambda l: l["start_ms"])
        s = np.array([l["start_ms"] for l in timed], dtype=np.float64) / 1000
        e = np.array([l.get("end_ms") if isinstance(l.get("end_ms"), (int, float)) else np.nan for l in timed],
                     dtype=np.float64) / 1000
        tx = [l.get("text") for l in timed]
        for l in timed:
            ws = [w["start_ms"] / 1000 for w in (l.get("words") or []) if isinstance(w.get("start_ms"), (int, float))]
            words.append(np.array(ws, dtype=np.float64))
    else:
        s = np.asarray(starts_ms, dtype=np.float64) / 1000
        e = (np.asarray(ends_ms, dtype=np.float64) / 1000) if ends_ms is not None else np.full(s.size, np.nan)
        tx = list(texts) if texts is not None else [None] * s.size
        if word_starts_ms is not None and len(word_starts_ms) == s.size:
            words = [np.asarray(w, dtype=np.float64) / 1000 for w in word_starts_ms]
        else:
            words = [np.zeros(0)] * s.size
    n = s.size
    nxt = np.concatenate([s[1:], [s[-1] + 5.0 if n else 0.0]])
    e = np.where(np.isfinite(e) & (e > s), np.minimum(e, np.maximum(nxt, s + 0.3)), nxt)
    span = np.maximum(e - s, 0.3)
    has_words = n > 0 and all(w.size >= 1 for w in words)
    sung = np.empty(n)
    for i in range(n):
        w = words[i] if words else np.zeros(0)
        if has_words and w.size >= 2:
            last = float(w[-1])
            sung[i] = min(span[i], (last - s[i]) + min(0.6, max(0.2, e[i] - last)))
        else:
            k = _n_words(tx[i])
            if k is not None:
                sung[i] = min(0.9 * span[i], max(0.7, SYL_S * k + 0.3), MAX_SUNG_S)
            else:
                sung[i] = min(0.8 * span[i], MAX_SUNG_S)
    sung = np.maximum(sung, 0.3)
    conf_end = s + np.maximum(0.25, 0.7 * sung)
    sung_end = s + sung
    prev_end = np.concatenate([[-np.inf], sung_end[:-1]])
    gap_before = s - prev_end
    gap_lo = np.where(np.isfinite(prev_end), prev_end + GAP_PAD_S, s - INTRO_GAP_S)
    gap_hi = s - PRE_PAD_S
    return Template(starts=s, ends=e, sung_end=sung_end, conf_end=conf_end, gap_lo=gap_lo, gap_hi=gap_hi,
                    gap_before=np.where(np.isfinite(gap_before), gap_before, 99.0), word_starts=words,
                    has_words=has_words, texts=[t or "" for t in tx])


def lines_from_json(obj) -> list[dict]:
    """Accept a lyrics.loaded payload, {"lines": [...]}, a bare list of lines, or an LRCLIB record with
    `syncedLyrics` (LRC text)."""
    if isinstance(obj, dict) and isinstance(obj.get("payload"), dict):
        obj = obj["payload"]
    if isinstance(obj, dict) and isinstance(obj.get("lines"), list):
        return obj["lines"]
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict) and isinstance(obj.get("syncedLyrics"), str):
        return parse_lrc(obj["syncedLyrics"])
    raise ValueError("unrecognised lyrics json (want lyrics.loaded payload, lines list or LRCLIB record)")


_TS = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")


def parse_lrc(text: str) -> list[dict]:
    out = []
    for raw in text.splitlines():
        stamps = _TS.findall(raw)
        body = _TS.sub("", raw).strip()
        if not stamps or not body:
            continue
        for m, sec in stamps:
            out.append({"start_ms": int(round((int(m) * 60 + float(sec)) * 1000)), "text": body, "words": []})
    out.sort(key=lambda l: l["start_ms"])
    for i, l in enumerate(out):
        l["end_ms"] = out[i + 1]["start_ms"] if i + 1 < len(out) else l["start_ms"] + 5000
    return out
