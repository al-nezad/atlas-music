"""Audio features for global alignment, all indexed by *media* time.

Format (EVAL.md): fps = 100 frames/s; `vocal_env` = Demucs vocals RMS (dB or linear, detected), optional
`onset_env` (vocal-band spectral flux), `mix_env` (mix RMS), `chroma` (12 x N at 10 Hz). Frames that were
never captured are NaN ("unknown", which is NOT silence: unknown frames carry no evidence either way).

Only numbers derived from audio are kept here; raw audio is never stored.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

FPS = 100
CHROMA_FPS = 10
DIGITAL_SILENCE_DB = -110.0  # rms of exact zeros is -120 dB
MIN_SEPARATION_DB = 6.0  # vocal-present vs absent clusters must be this far apart, else "no vocal evidence"


# ====================================================================== raw feature computation

def rms_db(wave: np.ndarray, sr: int, fps: int = FPS) -> np.ndarray:
    """RMS envelope (30 ms centred window) at `fps`, in dB."""
    wave = np.asarray(wave, dtype=np.float64)
    hop = max(1, int(sr / fps))
    w = hop * 3
    if wave.size < w:
        return np.zeros(0)
    e = np.sqrt(np.maximum(np.convolve(wave ** 2, np.ones(w) / w, "same")[::hop], 0.0))
    return 20.0 * np.log10(e + 1e-6)


def _stft_mag(mono: np.ndarray, sr: int, n: int, hop: int) -> np.ndarray:
    mono = np.asarray(mono, dtype=np.float32)
    if mono.size < n:
        return np.zeros((0, n // 2 + 1), np.float32)
    frames = 1 + (mono.size - n) // hop
    out = np.empty((frames, n // 2 + 1), np.float32)
    win = np.hanning(n).astype(np.float32)
    step = 2048  # bounded memory
    for a in range(0, frames, step):
        b = min(frames, a + step)
        idx = np.arange(n)[None, :] + hop * np.arange(a, b)[:, None]
        out[a:b] = np.abs(np.fft.rfft(mono[idx] * win, axis=1))
    return out


def spectral_flux(mono: np.ndarray, sr: int, fps: int = FPS, lo: float = 150.0, hi: float = 5000.0) -> np.ndarray:
    """Half-wave rectified log-magnitude flux in [lo, hi] Hz, at `fps` (frame-centred)."""
    hop = max(1, int(sr / fps))
    n = 1024 if sr <= 24000 else 2048
    mag = _stft_mag(mono, sr, n, hop)
    if mag.shape[0] < 2:
        return np.zeros(0)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    band = (freqs >= lo) & (freqs <= hi)
    lm = np.log1p(100.0 * mag[:, band])
    flux = np.maximum(np.diff(lm, axis=0), 0.0).sum(axis=1)
    flux = np.concatenate([[0.0], flux])
    pad = n // (2 * hop)
    return np.concatenate([np.zeros(pad), flux])


def chroma(mono: np.ndarray, sr: int, fps: int = CHROMA_FPS) -> np.ndarray:
    """12 x N chroma at `fps` (log-frequency folding of an STFT, 55 Hz .. 5 kHz), L2-normalised per frame."""
    hop = max(1, int(sr / fps))
    n = 4096 if sr > 24000 else 2048
    mag = _stft_mag(mono, sr, n, hop)
    if mag.shape[0] == 0:
        return np.zeros((12, 0), np.float32)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    ok = (freqs >= 55.0) & (freqs <= 5000.0)
    pc = (np.round(12 * np.log2(freqs[ok] / 440.0)) + 9) % 12  # A = 9 -> C = 0
    c = np.zeros((mag.shape[0], 12), np.float32)
    for k in range(12):
        c[:, k] = (mag[:, ok][:, pc == k] ** 2).sum(axis=1)
    c = np.sqrt(c)
    c /= np.linalg.norm(c, axis=1, keepdims=True) + 1e-9
    return c.T


def compute_features(mix: np.ndarray, vocals: np.ndarray | None, sr: int, t0_media_ms: float = 0.0) -> dict:
    """EVAL.md feature dict from one audio chunk (mix: (channels, n) or (n,); vocals: separated mono or None).
    Shared with the QA harness so live and offline features are computed identically."""
    mono = mix.mean(axis=0) if mix.ndim == 2 else mix
    voc = vocals if vocals is not None else mono
    out = {
        "t0_media_ms": float(t0_media_ms),
        "fps": FPS,
        "vocal_env": rms_db(voc, sr).astype(np.float16),
        "onset_env": spectral_flux(voc, sr).astype(np.float16),
        "mix_env": rms_db(mono, sr).astype(np.float16),
        "chroma": chroma(mono, sr).astype(np.float16),
    }
    n = out["vocal_env"].size
    out["onset_env"] = _fit(out["onset_env"], n)
    out["mix_env"] = _fit(out["mix_env"], n)
    return out


def _fit(x: np.ndarray, n: int) -> np.ndarray:
    if x.size >= n:
        return x[:n]
    return np.concatenate([x, np.full(n - x.size, x[-1] if x.size else 0, dtype=x.dtype)])


# ====================================================================== media-time feature store (live)

class FeatureTrack:
    """Per-track-generation store of features indexed by media time (frame = media_s * FPS).

    Live chunks overlap; the newest write wins except for a short head/tail trim (Demucs edge effects).
    Unwritten frames stay NaN (unknown)."""

    def __init__(self, gen: int, fps: int = FPS, max_s: float = 1200.0):
        self.gen = gen
        self.fps = fps
        self.max_frames = int(max_s * fps)
        self.vocal_db = np.full(0, np.nan, np.float32)
        self.onset = np.full(0, np.nan, np.float32)
        self.phon: np.ndarray | None = None  # (frames x 29) at PHON_FPS, NaN rows = unknown
        self.writes = 0

    def _grow(self, n: int) -> None:
        n = min(n, self.max_frames)
        if n > self.vocal_db.size:
            extra = max(n - self.vocal_db.size, 30 * self.fps)
            self.vocal_db = np.concatenate([self.vocal_db, np.full(extra, np.nan, np.float32)])
            self.onset = np.concatenate([self.onset, np.full(extra, np.nan, np.float32)])

    def write(self, media_start_s: float, vocal_db: np.ndarray, onset: np.ndarray | None = None,
              trim_head_s: float = 0.5, trim_tail_s: float = 0.2) -> int:
        """Store a chunk whose first frame is at media time `media_start_s`. Returns frames written."""
        v = np.asarray(vocal_db, dtype=np.float32)
        if v.size == 0:
            return 0
        a = int(round(trim_head_s * self.fps))
        b = v.size - int(round(trim_tail_s * self.fps))
        base = int(round(media_start_s * self.fps))
        lo, hi = base + a, base + b
        # clip to [0, max_frames)
        if hi <= 0 or lo >= self.max_frames:
            return 0
        s0 = max(0, -lo)
        lo += s0
        a += s0
        hi = min(hi, self.max_frames)
        b = a + (hi - lo)
        if b <= a:
            return 0
        self._grow(hi)
        self.vocal_db[lo:hi] = v[a:b]
        if onset is not None and np.asarray(onset).size >= b:
            self.onset[lo:hi] = np.asarray(onset, dtype=np.float32)[a:b]
        self.writes += 1
        return hi - lo

    def write_phon(self, media_start_s: float, post: np.ndarray, fps: int = 50, trim_head_s: float = 0.5,
                   trim_tail_s: float = 0.2) -> None:
        post = np.asarray(post, dtype=np.float32)
        if post.ndim != 2 or post.shape[0] == 0:
            return
        a = int(round(trim_head_s * fps))
        b = post.shape[0] - int(round(trim_tail_s * fps))
        base = int(round(media_start_s * fps))
        lo, hi = base + a, base + b
        cap = int(self.max_frames / self.fps * fps)
        if hi <= 0 or lo >= cap or b <= a:
            return
        s0 = max(0, -lo)
        lo, a = lo + s0, a + s0
        hi = min(hi, cap)
        b = a + (hi - lo)
        if b <= a:
            return
        if self.phon is None:
            self.phon = np.full((0, post.shape[1]), np.nan, np.float32)
        if hi > self.phon.shape[0]:
            extra = max(hi - self.phon.shape[0], 30 * fps)
            self.phon = np.concatenate([self.phon, np.full((extra, post.shape[1]), np.nan, np.float32)])
        self.phon[lo:hi] = post[a:b]

    @property
    def covered_s(self) -> float:
        return float(np.isfinite(self.vocal_db).sum()) / self.fps

    def feats(self) -> dict:
        has_on = bool(np.isfinite(self.onset).any())
        return {"t0": 0.0, "fps": self.fps, "vocal_db": self.vocal_db.astype(np.float64),
                "onset": self.onset.astype(np.float64) if has_on else None,
                "phon": self.phon, "phon_t0": 0.0, "phon_fps": 50}


# ====================================================================== npz loader (offline / QA files)

def to_db(x: np.ndarray) -> np.ndarray:
    """Envelope in dB. Linear RMS (non-negative, small) is converted; a dB envelope (has negatives) is kept."""
    x = np.asarray(x, dtype=np.float64)
    fin = x[np.isfinite(x)]
    if fin.size == 0:
        return x
    if fin.min() >= 0.0 and np.percentile(fin, 99) <= 4.0:
        return 20.0 * np.log10(np.maximum(x, 0.0) + 1e-6)
    return x


def load_npz(path) -> dict:
    """EVAL.md npz -> engine feature dict {t0 (s), fps, vocal_db, onset|None, mix_db|None, chroma|None}."""
    z = np.load(path, allow_pickle=False)
    keys = set(z.files)
    fps = int(z["fps"]) if "fps" in keys else FPS
    t0 = float(z["t0_media_ms"]) / 1000.0 if "t0_media_ms" in keys else 0.0
    if "vocal_env" not in keys:
        raise ValueError(f"{path}: no vocal_env (keys: {sorted(keys)})")
    out = {"t0": t0, "fps": fps, "vocal_db": to_db(z["vocal_env"]),
           "onset": z["onset_env"].astype(np.float64) if "onset_env" in keys else None,
           "mix_db": to_db(z["mix_env"]) if "mix_env" in keys else None,
           "chroma": z["chroma"].astype(np.float32) if "chroma" in keys else None,
           "meta": {k: z[k].tolist() for k in keys if z[k].ndim == 0 and k not in ("fps", "t0_media_ms")}}
    if "phon_post" in keys:
        out["phon"] = z["phon_post"].astype(np.float32)
        out["phon_fps"] = int(z["phon_fps"]) if "phon_fps" in keys else 50
        out["phon_t0"] = t0
    if fps != FPS:
        out = resample_feats(out, FPS)
    return out


def resample_feats(f: dict, fps: int) -> dict:
    src = f["fps"]
    n = f["vocal_db"].size
    m = int(n * fps / src)
    xs = np.arange(m) / fps
    xo = np.arange(n) / src
    g = dict(f, fps=fps)
    for k in ("vocal_db", "onset", "mix_db"):
        if f.get(k) is not None:
            g[k] = np.interp(xs, xo, f[k])
    return g


# ====================================================================== prepared evidence

@dataclass
class Prepared:
    """Evidence arrays on a 100 Hz media-time grid starting at t0 (s)."""
    t0: float
    fps: int
    cov: np.ndarray        # bool, frame captured
    act: np.ndarray        # vocal activity 0..1 (0 where unknown)
    act_c: np.ndarray      # activity minus its covered mean (0 where unknown)
    onset: np.ndarray      # phrase-onset strength >= 0 (0 where unknown)
    has_vocals: bool
    separation_db: float
    covered_s: float
    flux: np.ndarray | None = None  # vocal spectral flux, 0..2 (p95-normalised), 0 where unknown
    phon: np.ndarray | None = None  # CTC posteriors (frames x 29), NaN rows unknown
    phon_t0: float = 0.0
    phon_fps: int = 50


def otsu(x: np.ndarray, bins: int = 128) -> float:
    lo, hi = np.percentile(x, 1), np.percentile(x, 99.5)
    if hi - lo < 1e-6:
        return float(lo)
    h, e = np.histogram(np.clip(x, lo, hi), bins=bins, range=(lo, hi))
    c = (e[:-1] + e[1:]) / 2
    w0 = np.cumsum(h)
    w1 = w0[-1] - w0
    m0 = np.cumsum(h * c) / np.maximum(w0, 1)
    m1 = (np.sum(h * c) - np.cumsum(h * c)) / np.maximum(w1, 1)
    var = w0 * w1 * (m0 - m1) ** 2
    return float(c[int(np.argmax(var))])


def _box(x: np.ndarray, a: int, b: int) -> np.ndarray:
    """mean of x[t+a : t+b] for every t (zero padded)."""
    n = x.size
    c = np.concatenate([[0.0], np.cumsum(x)])
    t = np.arange(n)
    lo = np.clip(t + a, 0, n)
    hi = np.clip(t + b, 0, n)
    return (c[hi] - c[lo]) / max(1, b - a)


def prepare(feats: dict, use_flux: bool = False, onset_db: bool = False) -> Prepared:
    fps = int(feats.get("fps", FPS))
    db = np.asarray(feats["vocal_db"], dtype=np.float64)
    cov = np.isfinite(db)
    n_cov = int(cov.sum())
    act = np.zeros(db.size)
    sep = 0.0
    has = False
    # digital silence (rms of zeros = -120 dB: pre-roll before playback, capture gaps) is not part of the
    # level distribution: with it, Otsu splits "silence vs everything else" and every real frame lands in
    # the upper cluster (> 97 %) -> no_vocal_evidence for the whole track (live v1.0.6, Love Me Not MV)
    real = cov & (db > DIGITAL_SILENCE_DB)
    if int(real.sum()) >= 3 * fps:
        x = db[real]
        thr = otsu(x)
        lo_c, hi_c = x[x < thr], x[x >= thr]
        if lo_c.size and hi_c.size:
            sep = float(np.median(hi_c) - np.median(lo_c))
            frac = hi_c.size / x.size
            has = sep >= MIN_SEPARATION_DB and 0.04 <= frac <= 0.97
        if has:
            width = max(1.0, min(3.0, sep / 8.0))
            act[cov] = 1.0 / (1.0 + np.exp(-(db[cov] - thr) / width))
    mean = float(act[cov].mean()) if n_cov else 0.0
    act_c = np.where(cov, act - mean, 0.0)
    covf = cov.astype(np.float64)
    # phrase onset: activity in the next 200 ms minus activity in the 250 ms before (only where both known)
    after = _box(act, 0, int(0.2 * fps))
    before = _box(act, -int(0.25 * fps), -int(0.03 * fps))
    known = (_box(covf, -int(0.25 * fps), int(0.2 * fps)) > 0.9)
    onset = np.where(known, np.maximum(after - before, 0.0), 0.0)
    if onset_db and n_cov:
        # level rise in dB (local contrast): catches phrase starts after short dips in dense vocals, where
        # the activity curve stays saturated
        d0 = np.where(cov, db, np.nan)
        fill = float(np.nanpercentile(d0, 10)) if n_cov else -80.0
        d0 = np.where(cov, db, fill)
        rise = _box(d0, 0, int(0.15 * fps)) - _box(d0, -int(0.2 * fps), -int(0.03 * fps))
        rdb = np.where(known, np.clip(rise / 15.0, 0.0, 1.0), 0.0)
        onset = np.maximum(onset, rdb)
    if use_flux and feats.get("onset") is not None:
        fl = np.asarray(feats["onset"], dtype=np.float64)[: db.size]
        fl = np.where(np.isfinite(fl), fl, 0.0)
        p = np.percentile(fl[cov], 95) if n_cov else 0.0
        if p > 0:
            onset = onset + 0.3 * np.clip(fl / p, 0.0, 1.5) * act
    flux = None
    if feats.get("onset") is not None and n_cov:
        fl = np.asarray(feats["onset"], dtype=np.float64)[: db.size]
        if fl.size < db.size:
            fl = np.concatenate([fl, np.full(db.size - fl.size, np.nan)])
        okf = cov & np.isfinite(fl)
        if okf.sum() > fps:
            p95 = float(np.percentile(fl[okf], 95))
            if p95 > 0:
                flux = np.where(okf, np.clip(fl / p95, 0.0, 2.0), 0.0)
    if not has:
        act_c = np.zeros_like(act_c)
        onset = np.zeros_like(onset)
        flux = None
    phon = feats.get("phon")
    return Prepared(t0=float(feats.get("t0", 0.0)), fps=fps, cov=cov, act=act, act_c=act_c, onset=onset,
                    has_vocals=has, separation_db=sep, covered_s=n_cov / fps, flux=flux,
                    phon=None if phon is None else np.asarray(phon, dtype=np.float32),
                    phon_t0=float(feats.get("phon_t0", feats.get("t0", 0.0))),
                    phon_fps=int(feats.get("phon_fps", 50)))
