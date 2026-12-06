"""B3 audio features (EVAL.md storage rule: features only, never raw audio) and audio-to-audio alignment.

compute_features(x, sr, separator) -> dict of float16 arrays:
  vocal_env  Demucs htdemucs vocals RMS dB @100 fps
  onset_env  half-wave-rectified spectral flux of the vocals, 300-3400 Hz band @100 fps
  mix_env    mix RMS dB @100 fps
  chroma     12 x N @10 fps of the mix (log-magnitude, per-frame L2-normalised)
align(fa, fb) -> Δ seconds with b_media = a_media + Δ (chroma coarse search, then 100 fps refinement),
  plus windowed consistency diagnostics.
"""

from __future__ import annotations

import numpy as np
from pathlib import Path

FPS = 100
CHROMA_FPS = 10


def rms_db(x: np.ndarray, sr: int, fps: int = FPS) -> np.ndarray:
    x = np.asarray(x, dtype=np.float64)
    hop = int(round(sr / fps))
    n = x.size // hop
    if n == 0:
        return np.zeros(0)
    fr = x[: n * hop].reshape(n, hop)
    # 30 ms centred window = 3 hops
    e = (fr ** 2).mean(axis=1)
    e = np.convolve(e, np.ones(3) / 3, "same")
    return 20.0 * np.log10(np.sqrt(e) + 1e-6)


def _stft_mag(x: np.ndarray, sr: int, hop: int, n_fft: int) -> tuple[np.ndarray, np.ndarray]:
    x = np.asarray(x, dtype=np.float32)
    pad = n_fft // 2
    xp = np.concatenate([np.zeros(pad, np.float32), x, np.zeros(pad, np.float32)])
    n = 1 + (xp.size - n_fft) // hop
    if n <= 0:
        return np.zeros((0, n_fft // 2 + 1)), np.fft.rfftfreq(n_fft, 1 / sr)
    win = np.hanning(n_fft).astype(np.float32)
    out = np.empty((n, n_fft // 2 + 1), np.float32)
    step = 2048
    for i in range(0, n, step):
        k = np.arange(i, min(n, i + step))
        idx = k[:, None] * hop + np.arange(n_fft)[None, :]
        out[k - 0] = np.abs(np.fft.rfft(xp[idx] * win, axis=1))
    return out, np.fft.rfftfreq(n_fft, 1 / sr)


def band_flux(x: np.ndarray, sr: int, lo=300.0, hi=3400.0, fps: int = FPS) -> np.ndarray:
    hop = int(round(sr / fps))
    mag, f = _stft_mag(x, sr, hop, 2048)
    if mag.shape[0] == 0:
        return np.zeros(0)
    b = (f >= lo) & (f <= hi)
    lm = np.log1p(100.0 * mag[:, b])
    d = np.maximum(np.diff(lm, axis=0, prepend=lm[:1]), 0.0).sum(axis=1)
    return d[: x.size // hop]


def chroma(x: np.ndarray, sr: int, fps: int = CHROMA_FPS) -> np.ndarray:
    hop = int(round(sr / fps))
    mag, f = _stft_mag(x, sr, hop, 8192)
    if mag.shape[0] == 0:
        return np.zeros((12, 0))
    b = (f >= 60) & (f <= 5000)
    pc = (np.round(12 * np.log2(f[b] / 440.0)) + 9) % 12
    lm = np.log1p(10.0 * mag[:, b])
    c = np.zeros((mag.shape[0], 12))
    for k in range(12):
        c[:, k] = lm[:, pc == k].sum(axis=1)
    c /= np.linalg.norm(c, axis=1, keepdims=True) + 1e-9
    return c.T[:, : x.size // hop]


def demucs_vocals(x: np.ndarray, sr: int):
    """x (ch, n) float32 -> (vocals mono at model sr, model sr). CUDA if available."""
    import os
    import torch
    import torchaudio
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from demucs.apply import apply_model
    from demucs.pretrained import get_model
    global _MODEL
    try:
        _MODEL
    except NameError:
        _MODEL = None
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    if _MODEL is None:
        _MODEL = get_model("htdemucs").to(dev).eval()
    m = _MODEL
    if x.ndim == 1:
        x = np.stack([x, x])
    if x.shape[0] == 1:
        x = np.concatenate([x, x])
    t = torch.from_numpy(np.ascontiguousarray(x[:2], dtype=np.float32))
    if sr != m.samplerate:
        t = torchaudio.functional.resample(t, sr, m.samplerate)
    with torch.inference_mode():
        out = apply_model(m, t.unsqueeze(0).to(dev), device=dev, split=True, overlap=0.25, progress=False)[0]
        v = out[m.sources.index("vocals")].mean(0).float().cpu().numpy()
    del out
    if dev == "cuda":
        torch.cuda.empty_cache()
    return v, m.samplerate


def compute_features(x: np.ndarray, sr: int, with_vocals: bool = True, t0_media_s: float | None = None) -> dict:
    """x: (ch, n) float32 mix."""
    mono = x.mean(axis=0) if x.ndim == 2 else x
    feats = {"fps": np.int32(FPS), "mix_env": rms_db(mono, sr).astype(np.float16),
             "chroma": chroma(mono, sr).astype(np.float16)}
    feats.update(gate_features(x, sr, t0_media_s or 0.0))
    if with_vocals:
        v, vsr = demucs_vocals(x, sr)
        feats["vocal_env"] = rms_db(v, vsr).astype(np.float16)
        feats["onset_env"] = band_flux(v, vsr).astype(np.float16)
        feats.update(phonetic_features(v, vsr))
    return feats


class _RecDeque(__import__("collections").deque):
    """deque that also logs every append (used to record the gate's own per-frame decisions)."""

    def __init__(self, log, *a, **k):
        super().__init__(*a, **k)
        self.log = log

    def append(self, v):
        self.log.append(v)
        super().append(v)


def gate_features(x, sr, t0_media_s: float, chunk_s: float = 0.5, max_onsets: int = 40) -> dict:
    """A9 intro-gate features + decision trace from backend.align.vocal_gate itself (its own frame
    features, score, hysteresis and onset logic; nothing reimplemented here). The mix is pushed in
    media-time-stamped chunks exactly like the app does. After each sustained onset the gate's reject() is
    called so the trace lists every successive sustained onset (the app's A9 release rules then pick one).
    Arrays at 100 fps (gate hop 10 ms), frame 0 = media time gate_t0."""
    try:
        from backend.align import vocal_gate as vg
    except Exception as e:  # module missing: features still valid without the gate block
        return {"gate_error": np.asarray(f"{type(e).__name__}: {e}"[:200])}
    try:
        g = vg.VocalOnsetGate()
        feats_log, recent_log, score_log = [], [], []
        orig_ff = g._frame_features

        def ff(fr):
            r = orig_ff(fr)
            feats_log.append(r)
            return r
        g._frame_features = ff
        g._recent = _RecDeque(recent_log, maxlen=g._recent.maxlen)
        g._scores = _RecDeque(score_log, maxlen=g._scores.maxlen)
        xx = x if x.ndim == 2 else x[None, :]
        step = int(chunk_s * sr)
        onsets, last = [], None
        for i in range(0, xx.shape[1], step):
            on = g.push(xx[:, i:i + step], sr, t0_media_s + i / sr)
            if on is not None and on != last:
                onsets.append(float(on))
                last = on
                if len(onsets) >= max_onsets:
                    break
                g.reject()
                # rebind recorders after reject (reject keeps the deques, nothing to do)
        n = min(len(feats_log), len(score_log), len(recent_log))
        fl = np.asarray(feats_log[:n], dtype=np.float64).reshape(-1, 4)
        return {"gate_t0": np.float64(score_log[0][0] if score_log else t0_media_s),
                "gate_level": fl[:, 0].astype(np.float16), "gate_flat": fl[:, 1].astype(np.float16),
                "gate_harm": fl[:, 2].astype(np.float16), "gate_flux": fl[:, 3].astype(np.float16),
                "gate_score": np.asarray([s for _, s in score_log[:n]], np.float16),
                "gate_active": np.asarray([a for _, a in recent_log[:n]], np.uint8),
                "gate_onsets": np.asarray(onsets, np.float64),
                "gate_first_onset": np.float64(onsets[0] if onsets else np.nan)}
    except Exception as e:
        return {"gate_error": np.asarray(f"{type(e).__name__}: {e}"[:200])}


PHON_FLAG = Path(__file__).resolve().parents[2] / ".eval" / "PHON_ON"


def phonetic_features(vocals_mono, sr) -> dict:
    """CTC phonetic posteriors from the alignment agent's backend.align.phonetic (only once QA has set the
    .eval/PHON_ON flag after that module was confirmed ready). Never raises."""
    if not PHON_FLAG.exists():
        return {}
    try:
        from backend.align.phonetic import posteriors
        r = posteriors(np.asarray(vocals_mono, dtype=np.float32), sr)
        out = {"phon_post": np.asarray(r["phon_post"], dtype=np.float16),
               "phon_fps": np.asarray(r["phon_fps"]),
               "phon_labels": np.asarray(r["phon_labels"])}
        return out
    except Exception as e:  # features without phon_post are still valid for everything else
        import sys
        print(f"phonetic posteriors failed: {type(e).__name__}: {e}", file=sys.stderr)
        return {"phon_error": np.asarray(f"{type(e).__name__}: {e}"[:200])}


# ------------------------------------------------------------------ alignment

def _z(a):
    a = np.asarray(a, dtype=np.float64)
    s = a.std()
    return (a - a.mean()) / s if s > 1e-9 else a * 0


def _xcorr_lags(a: np.ndarray, b: np.ndarray, lags: np.ndarray, min_overlap: int) -> np.ndarray:
    """Normalized correlation of b[t] with a[t + lag]... returns NCC per lag (frames).
    Convention: lag L means b frame i corresponds to a frame i - L  (b = a delayed by L)."""
    out = np.full(lags.size, -1.0)
    na, nb = a.shape[-1], b.shape[-1]
    for k, L in enumerate(lags):
        L = int(L)
        if L >= 0:
            aa, bb = a[..., : max(0, min(na, nb - L))], b[..., L: L + na]
        else:
            aa, bb = a[..., -L: -L + nb], b[..., : max(0, min(nb, na + L))]
        n = min(aa.shape[-1], bb.shape[-1])
        if n < min_overlap:
            continue
        aa, bb = aa[..., :n], bb[..., :n]
        if aa.ndim == 2:  # chroma: mean cosine similarity, centred
            num = (aa * bb).sum(axis=0)
            out[k] = float(num.mean())
        else:
            za, zb = _z(aa), _z(bb)
            out[k] = float((za * zb).mean())
    return out


def align(fa: dict, fb: dict, t0a_ms: float, t0b_ms: float, max_lag_s: float = 60.0) -> dict:
    """Δ (s): media time in b = media time in a + Δ. Uses chroma (10 fps) coarse, then mix_env+onset_env
    (100 fps) fine within ±0.5 s; windowed (20 s) fine lags for consistency."""
    ca = np.asarray(fa["chroma"], np.float64)
    cb = np.asarray(fb["chroma"], np.float64)
    ca = ca - ca.mean(axis=1, keepdims=True)
    cb = cb - cb.mean(axis=1, keepdims=True)
    ca /= np.linalg.norm(ca, axis=0, keepdims=True) + 1e-9
    cb /= np.linalg.norm(cb, axis=0, keepdims=True) + 1e-9
    lags = np.arange(-int(max_lag_s * CHROMA_FPS), int(max_lag_s * CHROMA_FPS) + 1)
    ncc = _xcorr_lags(ca, cb, lags, min_overlap=30 * CHROMA_FPS)
    kb = int(np.argmax(ncc))
    far = np.abs(lags - lags[kb]) >= 2 * CHROMA_FPS
    runner = float(ncc[far].max()) if far.any() else -1.0
    coarse_frames = int(lags[kb])  # chroma-frame lag (b frame i ~ a frame i - L)

    def fine_sig(f):
        parts = [_z(np.asarray(f["mix_env"], np.float64))]
        if "onset_env" in f:
            parts.append(_z(np.asarray(f["onset_env"], np.float64)))
        if "vocal_env" in f:
            parts.append(_z(np.asarray(f["vocal_env"], np.float64)))
        n = min(p.size for p in parts)
        return np.stack([p[:n] for p in parts])

    sa, sb = fine_sig(fa), fine_sig(fb)
    c0 = coarse_frames * (FPS // CHROMA_FPS)
    flags = np.arange(c0 - 50, c0 + 51)

    def fine(a, b):
        vals = np.full(flags.size, -1.0)
        for k, L in enumerate(flags):
            rr = [_xcorr_lags(a[i], b[i], np.array([L]), 8 * FPS)[0] for i in range(a.shape[0])]
            vals[k] = float(np.mean(rr))
        k = int(np.argmax(vals))
        # parabolic interpolation
        off = 0.0
        if 0 < k < vals.size - 1:
            y0, y1, y2 = vals[k - 1], vals[k], vals[k + 1]
            den = y0 - 2 * y1 + y2
            off = 0.5 * (y0 - y2) / den if abs(den) > 1e-12 else 0.0
        return flags[k] + off, float(vals[k])

    L, peak = fine(sa, sb)
    # windowed fine lags: 20 s windows of b
    win, wl = 20 * FPS, []
    for s in range(0, sb.shape[1] - win + 1, 10 * FPS):
        bb = sb[:, s: s + win]
        best, bestv = None, -2
        for Lw in range(int(round(L)) - 50, int(round(L)) + 51):
            ai = s - Lw  # a frame aligned to b frame s
            if ai < 0 or ai + win > sa.shape[1]:
                continue
            aa = sa[:, ai: ai + win]
            v = float(np.mean([(_z(aa[i]) * _z(bb[i])).mean() for i in range(aa.shape[0])]))
            if v > bestv:
                best, bestv = Lw, v
        if best is not None:
            wl.append((s / FPS, best, round(bestv, 3)))
    # b frame i <-> a frame i - L  =>  media_b(i) = t0b + i/FPS ; media_a = t0a + (i - L)/FPS
    # Δ = media_b - media_a = (t0b - t0a)/1000 + L/FPS
    delta = (t0b_ms - t0a_ms) / 1000.0 + L / FPS
    wls = np.array([w[1] for w in wl], dtype=float) if wl else np.zeros(0)
    good = wls[np.array([w[2] for w in wl]) >= 0.3] if wl else wls
    spread = float(np.median(np.abs(good - np.median(good)))) * 1000 / FPS if good.size else None
    return {"delta_s": round(delta, 4), "lag_frames": round(float(L), 2), "fine_peak": round(peak, 3),
            "coarse_peak": round(float(ncc[kb]), 3), "coarse_runner": round(runner, 3),
            "windows": wl, "win_mad_ms": None if spread is None else round(spread, 1),
            "win_n_good": int(good.size)}


def local_windows(fa: dict, fb: dict, t0a_ms: float, t0b_ms: float, win_s: float = 15.0, step_s: float = 5.0,
                  max_lag_s: float = 40.0) -> list[dict]:
    """Piecewise alignment for videos with edits (inserted intros, skits, extra verses): for each b window,
    the best a position by chroma (10 fps, ±max_lag_s around nothing -- full search within range), refined
    on the 100 fps envelopes (±0.5 s). Returns [{b0_s, b1_s (b media), delta_s, peak, chroma_margin}]."""
    ca = np.asarray(fa["chroma"], np.float64)
    cb = np.asarray(fb["chroma"], np.float64)
    ca = ca - ca.mean(axis=1, keepdims=True)
    cb = cb - cb.mean(axis=1, keepdims=True)
    ca /= np.linalg.norm(ca, axis=0, keepdims=True) + 1e-9
    cb /= np.linalg.norm(cb, axis=0, keepdims=True) + 1e-9
    off0 = (t0b_ms - t0a_ms) / 1000.0  # media offset of the two captures' frame 0

    def sig(f):
        parts = [_z(np.asarray(f[k], np.float64)) for k in ("mix_env", "onset_env", "vocal_env") if k in f]
        n = min(p.size for p in parts)
        return np.stack([p[:n] for p in parts])

    sa, sb = sig(fa), sig(fb)
    wc, stc = int(win_s * CHROMA_FPS), int(step_s * CHROMA_FPS)
    out = []
    for s in range(0, cb.shape[1] - wc + 1, stc):
        bb = cb[:, s: s + wc]
        vals = []
        for ai in range(0, ca.shape[1] - wc + 1):
            # restrict to |media delta| <= max_lag_s
            dm = off0 + (s - ai) / CHROMA_FPS
            if abs(dm) > max_lag_s:
                vals.append(-1.0)
                continue
            vals.append(float((ca[:, ai: ai + wc] * bb).sum(axis=0).mean()))
        if not vals:
            continue
        vals = np.array(vals)
        k = int(np.argmax(vals))
        far = np.abs(np.arange(vals.size) - k) >= 2 * CHROMA_FPS
        runner = float(vals[far].max()) if far.any() else -1.0
        # fine: b frames [s*10, s*10+win] vs a around k*10
        S, A, W = s * (FPS // CHROMA_FPS), k * (FPS // CHROMA_FPS), int(win_s * FPS)
        if S + W > sb.shape[1]:
            continue
        best, bestv = None, -2.0
        for aj in range(A - 50, A + 51):
            if aj < 0 or aj + W > sa.shape[1]:
                continue
            v = float(np.mean([(_z(sa[r, aj: aj + W]) * _z(sb[r, S: S + W])).mean() for r in range(sa.shape[0])]))
            if v > bestv:
                best, bestv = aj, v
        if best is None:
            continue
        out.append({"b0_s": round(t0b_ms / 1000 + S / FPS, 2), "b1_s": round(t0b_ms / 1000 + (S + W) / FPS, 2),
                    "delta_s": round(off0 + (S - best) / FPS, 3), "peak": round(bestv, 3),
                    "chroma_margin": round(float(vals[k]) - runner, 3)})
    return out


def ref_time(a_ms: float, windows: list[dict], min_peak: float = 0.5, tol_s: float = 0.15, min_hits: int = 2):
    """Map an album-timed instant (a media ms) into b media ms using good local windows whose b range
    contains the mapped instant; None if unverifiable or the covering windows disagree by > tol_s."""
    hits = []
    for w in windows:
        if w["peak"] < min_peak:
            continue
        t = a_ms / 1000 + w["delta_s"]
        if w["b0_s"] <= t <= w["b1_s"]:
            hits.append(w["delta_s"])
    if len(hits) < min_hits:  # a single window can lock onto a repeated chorus elsewhere
        return None
    if max(hits) - min(hits) > tol_s:
        return None
    return a_ms + 1000 * float(np.median(hits))
