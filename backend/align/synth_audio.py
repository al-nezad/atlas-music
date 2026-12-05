"""Synthetic audio for the A9 intro-gate tests (16 kHz mono): instrumental beds, sung phrases, speech,
sound-effect transients. Deterministic with a seed; no recorded material."""

from __future__ import annotations

import numpy as np

SR = 16000


def _tone(f0, dur, rng, harmonics=8, decay=0.6, vibrato=0.0, formants=None):
    t = np.arange(int(dur * SR)) / SR
    f = f0 * (1 + vibrato * np.sin(2 * np.pi * 5.5 * t) + (0.004 * rng.standard_normal(t.size) if vibrato else 0))
    ph = 2 * np.pi * np.cumsum(f) / SR
    y = np.zeros_like(t)
    for h in range(1, harmonics + 1):
        a = decay ** (h - 1)
        if formants is not None:
            fh = f0 * h
            a *= sum(np.exp(-((fh - F) / 180.0) ** 2) for F in formants) + 0.05
        y += a * np.sin(h * ph + rng.uniform(0, 2 * np.pi))
    return y


def instrumental(dur, rng, level=0.12, drums=True):
    """Chords (three voices, change every 2 s) + bass + kick/hi-hat."""
    n = int(dur * SR)
    y = np.zeros(n)
    roots = [110.0, 98.0, 130.8, 87.3]
    for k, a in enumerate(range(0, n, 2 * SR)):
        r = roots[k % len(roots)]
        seg = sum(_tone(r * m, 2.0, rng, harmonics=6, decay=0.5) for m in (1.0, 1.26, 1.5))
        seg += 0.8 * _tone(r / 2, 2.0, rng, harmonics=3, decay=0.4)
        b = min(n, a + seg.size)
        y[a:b] += seg[: b - a]
    if drums:
        for a in range(0, n, SR // 2):
            m = min(n - a, 1600)
            y[a:a + m] += 1.5 * np.sin(2 * np.pi * 55 * np.arange(m) / SR) * np.exp(-np.arange(m) / 400)
            h = min(n - a - SR // 4, 400) if a + SR // 4 < n else 0
            if h > 0:
                hh = rng.standard_normal(h) * np.exp(-np.arange(h) / 80)
                hh = np.diff(np.concatenate([[0], hh]))  # high-passed noise
                y[a + SR // 4:a + SR // 4 + h] += 0.6 * hh
    return level * y / (np.abs(y).max() + 1e-9)


def singing(dur, rng, level=0.35, f0=220.0):
    """Sung phrases (2-3 s, 0.4 s breaths), vibrato, vowel formants, syllable modulation."""
    n = int(dur * SR)
    y = np.zeros(n)
    a = 0
    while a < n:
        ph = rng.uniform(2.0, 3.0)
        notes = int(ph / 0.5)
        seg = np.concatenate([_tone(f0 * 2 ** (rng.integers(-3, 5) / 12), ph / notes, rng, harmonics=12,
                                    decay=0.85, vibrato=0.01, formants=(rng.choice([700, 400, 300]),
                                                                        rng.choice([1200, 2000, 2300])))
                              for _ in range(notes)])
        # breath / aspiration noise (band-limited) and a short room reverb: real voices are not pure tones
        br = rng.standard_normal(seg.size)
        br = np.convolve(br, np.hanning(9) / 4.5, "same") - np.convolve(br, np.hanning(61) / 30.5, "same")
        seg = seg + 1.0 * br * (np.abs(seg).max() / (np.abs(br).max() + 1e-9))
        for d, g_ in ((0.023, 0.5), (0.041, 0.35), (0.067, 0.25)):
            k = int(d * SR)
            seg[k:] += g_ * seg[:-k]
        env = 0.6 + 0.4 * np.abs(np.sin(np.pi * 4.0 * np.arange(seg.size) / SR))
        seg *= env * np.minimum(1, np.minimum(np.arange(seg.size), seg.size - np.arange(seg.size)) / 400)
        b = min(n, a + seg.size)
        y[a:b] += seg[: b - a]
        a = b + int(0.4 * SR)
    return level * y / (np.abs(y).max() + 1e-9)


def speech(dur, rng, level=0.3):
    """Spoken voice: low, gliding f0, short syllables, frequent pauses."""
    n = int(dur * SR)
    y = np.zeros(n)
    a = 0
    while a < n:
        syl = rng.uniform(0.12, 0.25)
        seg = _tone(rng.uniform(100, 140), syl, rng, harmonics=14, decay=0.8, vibrato=0.04,
                    formants=(rng.choice([500, 700]), rng.choice([1500, 1800])))
        seg *= np.hanning(seg.size)
        b = min(n, a + seg.size)
        y[a:b] += seg[: b - a]
        a = b + int(rng.uniform(0.08, 0.6) * SR)
    return level * y / (np.abs(y).max() + 1e-9)


def effects(dur, rng, level=0.5, every_s=1.5):
    """Sound-effect transients: broadband noise bursts / whooshes."""
    n = int(dur * SR)
    y = np.zeros(n)
    for a in range(int(0.3 * SR), n, int(every_s * SR)):
        m = min(n - a, int(rng.uniform(0.05, 0.6) * SR))
        y[a:a + m] += rng.standard_normal(m) * np.hanning(m)
    return level * y / (np.abs(y).max() + 1e-9)


def place(total_s, *parts):
    """Mix parts [(start_s, signal), ...] into one track of total_s seconds."""
    y = np.zeros(int(total_s * SR))
    for start, sig in parts:
        a = int(start * SR)
        b = min(y.size, a + sig.size)
        if b > a:
            y[a:b] += sig[: b - a]
    return y.astype(np.float32)
