"""Scoring helpers shared by B1/B2/B3 (pure, stdlib + numpy; unit-tested in tests/eval)."""

from __future__ import annotations

import hashlib
import re
import unicodedata

import numpy as np


def summarize(errors_ms, weights=None) -> dict:
    """Signed errors (pred - truth, ms) -> MAE, P50/P90 of |err|, % within 100/200/300 ms, mean bias.
    Optional weights (e.g. 1/n_words per song so every song counts once)."""
    e = np.asarray(list(errors_ms), dtype=float)
    if e.size == 0:
        return {"n": 0}
    a = np.abs(e)
    w = np.ones_like(a) if weights is None else np.asarray(list(weights), dtype=float)
    w = w / w.sum()
    order = np.argsort(a)
    cw = np.cumsum(w[order])

    def wq(q):
        return float(a[order][min(len(a) - 1, int(np.searchsorted(cw, q - 1e-12)))])

    return {
        "n": int(e.size),
        "mae": round(float(np.sum(w * a)), 1),
        "p50": round(wq(0.5), 1),
        "p90": round(wq(0.9), 1),
        "bias": round(float(np.sum(w * e)), 1),
        "w100": round(100 * float(np.sum(w * (a <= 100))), 1),
        "w200": round(100 * float(np.sum(w * (a <= 200))), 1),
        "w300": round(100 * float(np.sum(w * (a <= 300))), 1),
    }


def song_key(artist: str, title: str) -> str:
    def n(s):
        s = unicodedata.normalize("NFKC", s or "").casefold()
        return re.sub(r"[^\w]+", " ", s).strip()
    return f"{n(artist)}|{n(title)}"


def split_of(artist: str, title: str, dev_pct: int = 70, seed: str = "starlyrics-b1") -> str:
    """Stable song-level split: 'dev' or 'held' from a salted SHA-1 of the normalized song key."""
    h = hashlib.sha1((seed + "|" + song_key(artist, title)).encode("utf-8")).hexdigest()
    return "dev" if int(h[:8], 16) % 100 < dev_pct else "held"


def word_tokens(text: str) -> list[str]:
    """Whitespace tokens exactly as estimate.js splits a line."""
    return [t for t in re.sub(r"\s+", " ", text or "").strip().split(" ") if t]


def tok_norm(t: str) -> str:
    return re.sub(r"[^\w']+", "", unicodedata.normalize("NFKC", t).casefold())


def tokens_match(est_tokens: list[str], truth_tokens: list[str]) -> bool:
    return len(est_tokens) == len(truth_tokens) and all(
        tok_norm(a) == tok_norm(b) for a, b in zip(est_tokens, truth_tokens))
