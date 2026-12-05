"""Synthetic songs + vocal envelopes for tests.

The generative model is deliberately *not* the aligner's template. Real singing starts late and jitters
(bias +120 ms, sd 200 ms, 5 % of lines up to +-0.8 s off). Phrase lengths are random fractions of the
span, with syllable dips inside phrases. Some lines are not sung, there are extra ad-libs that are not in
the LRC, and backing-vocal bleed adds noise.
"""

from __future__ import annotations

import numpy as np

FPS = 100


def make_song(rng: np.random.Generator, n_verse: int = 8, n_chorus: int = 4, repeats: int = 3,
              intro_s: float = 8.0, even: bool = False) -> list[dict]:
    """LRC-like lines (lyric time): verse/chorus structure; choruses are exact repeats (same text + timing)."""
    def block(n, tag):
        if even:
            spans = np.full(n, 4.0)
        else:
            spans = rng.uniform(2.2, 5.8, n)
        words = rng.integers(3, 10, n)
        return [(float(sp), int(w), f"{tag} line {k} " + " ".join(["la"] * int(w - 3))) for k, (sp, w) in
                enumerate(zip(spans, words))]

    chorus = block(n_chorus, "chorus")
    parts = []
    for r in range(repeats):
        parts.append(block(n_verse, f"verse{r}"))
        parts.append(chorus)
    t = intro_s
    lines = []
    for p_i, part in enumerate(parts):
        for sp, w, text in part:
            lines.append({"start_ms": int(t * 1000), "text": text, "nwords": w})
            t += sp
        t += 0.0 if even else float(rng.uniform(1.0, 6.0))  # instrumental break between sections
    for i, l in enumerate(lines):
        l["end_ms"] = lines[i + 1]["start_ms"] if i + 1 < len(lines) else l["start_ms"] + 5000
        l["words"] = []
    return lines


def sung_events(rng: np.random.Generator, lines: list[dict], bias: float = 0.12, sd: float = 0.2,
                drop: float = 0.06, adlibs: float = 0.15) -> list[tuple[float, float]]:
    """(onset, end) of real singing in *lyric* time."""
    ev = []
    for l in lines:
        if rng.random() < drop:
            continue
        s, e = l["start_ms"] / 1000, l["end_ms"] / 1000
        j = bias + rng.normal(0, sd)
        if rng.random() < 0.05:
            j += rng.uniform(-0.8, 0.8)
        on = s + j
        length = (e - s) * rng.uniform(0.5, 0.97)
        ev.append((on, on + max(0.4, length)))
        if rng.random() < adlibs:  # ad-lib in the gap after the line
            a = on + length + rng.uniform(0.2, 0.8)
            ev.append((a, a + rng.uniform(0.3, 1.0)))
    return ev


def render_env(rng: np.random.Generator, events_media: list[tuple[float, float]], media_len_s: float,
               floor_db: float = -62.0, level_db: float = -22.0, bleed_db: float = -50.0) -> np.ndarray:
    """Demucs-like vocal dB envelope at 100 Hz for singing events given in media time."""
    n = int(media_len_s * FPS)
    db = floor_db + rng.normal(0, 2.5, n)
    # occasional bleed bursts (drums / synths leaking into the vocal stem)
    for _ in range(int(media_len_s / 6)):
        a = int(rng.uniform(0, media_len_s) * FPS)
        db[a:a + int(rng.uniform(5, 30))] = bleed_db + rng.normal(0, 3)
    for on, off in events_media:
        a, b = int(round(on * FPS)), int(round(off * FPS))
        if b <= 0 or a >= n:
            continue
        a, b = max(a, 0), min(b, n)
        seg = level_db + rng.normal(0, 2.0, b - a)
        # syllable dips every ~250 ms
        k = a + int(rng.uniform(15, 30))
        while k < b - 10:
            seg[k - a:k - a + 4] -= rng.uniform(6, 14)
            k += int(rng.uniform(15, 35))
        db[a:b] = seg
    return db


def feats_for(rng, lines, mapping, media_len_s: float, **kw) -> dict:
    """mapping(t_lyr) -> t_media or None (removed). Returns engine feature dict."""
    ev = []
    for on, off in sung_events(rng, lines, **kw):
        a, b = mapping(on), mapping(off)
        if a is None or b is None:
            continue
        ev.append((a, b))
    db = render_env(rng, ev, media_len_s)
    return {"t0": 0.0, "fps": FPS, "vocal_db": db, "onset": None}


def truncate(feats: dict, upto_s: float, start_s: float = 0.0) -> dict:
    """Progressive capture: only media [start_s, upto_s) known."""
    db = feats["vocal_db"].copy()
    db[: int(start_s * FPS)] = np.nan
    db[int(upto_s * FPS):] = np.nan
    return dict(feats, vocal_db=db)


def write_npz(path, feats: dict) -> None:
    """Synthetic file in the EVAL.md format (for exercising the evaluate CLI)."""
    db = np.asarray(feats["vocal_db"])
    np.savez(path, t0_media_ms=np.float64(feats.get("t0", 0.0) * 1000), fps=np.int64(FPS),
             vocal_env=db.astype(np.float16), onset_env=np.zeros(db.size, np.float16),
             mix_env=db.astype(np.float16), chroma=np.zeros((12, db.size // 10), np.float16))
