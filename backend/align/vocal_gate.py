"""A9 intro gate: model-free sustained vocal-onset detector (numpy only, runs in the app process).

Input: the loopback mix (any sample rate / channels), pushed in media-time-stamped chunks. Internally 16 kHz
mono, 25 ms frames, 10 ms hop. Per frame:
  - band energy 300-3400 Hz (dB) vs a rolling baseline (20th percentile of the last BASELINE_S): >= +5 dB;
  - spectral flatness of that band in [0.08, 0.65] (not noise-like transients, not a pure tone);
  - harmonicity: peak of the normalised autocorrelation in the 80-400 Hz pitch range (voiced sound);
  - spectral flux of the band (onset energy), used to start a phrase.
A frame is active when the combined score passes with hysteresis (on >= ON_SCORE, off < OFF_SCORE). An onset
is "sustained" when >= SUSTAIN_S of the last WINDOW_S are active; its time is the first active frame of that
run. CPU: one 512-point FFT per 10 ms hop (well under 3 % of a core).

The gate only says "sustained voice-like sound starts here"; the A9 release rules (window around the first
LRC line, failsafe) live in backend.autosync.
"""

from __future__ import annotations

import collections

import numpy as np

SR = 16000
FRAME = 400          # 25 ms
HOP = 160            # 10 ms
NFFT = 512
BAND = (300.0, 3400.0)
BASELINE_S = 8.0
RISE_DB = 5.0
FLAT_LO, FLAT_HI = 0.08, 0.65
HARM_MIN = 0.35
ON_SCORE, OFF_SCORE = 0.75, 0.45
SUSTAIN_S, WINDOW_S = 0.40, 0.60
BACK_SCORE, BACK_S = 0.3, 1.0
BREAK_S = 0.5
MIN_LEVEL_DB = -60.0  # absolute floor: silence never counts


def to_16k_mono(x: np.ndarray, sr: int) -> np.ndarray:
    """(channels, n) or (n,) float -> 16 kHz mono (box-filtered decimation / linear resample)."""
    x = np.asarray(x, dtype=np.float32)
    mono = x.mean(axis=0) if x.ndim == 2 else x
    if sr == SR:
        return mono
    if sr % SR == 0:
        k = sr // SR
        n = mono.size // k
        return mono[: n * k].reshape(n, k).mean(axis=1)
    t = np.arange(0, mono.size / sr, 1.0 / SR)
    return np.interp(t, np.arange(mono.size) / sr, mono).astype(np.float32)


class VocalOnsetGate:
    def __init__(self):
        self.reset()
        freqs = np.fft.rfftfreq(NFFT, 1.0 / SR)
        self._band = (freqs >= BAND[0]) & (freqs <= BAND[1])
        self._win = np.hanning(FRAME).astype(np.float32)
        self._lag_lo, self._lag_hi = SR // 400, SR // 80

    def reset(self) -> None:
        self._buf = np.zeros(0, np.float32)
        self._buf_t0: float | None = None       # media time of _buf[0]
        self._hist = collections.deque(maxlen=int(BASELINE_S * 100))
        self._recent = collections.deque(maxlen=int(WINDOW_S * 100))  # (t, active)
        self._scores = collections.deque(maxlen=150)  # (t, score) for onset back-tracking
        self._prev_mag = None
        self._active = False
        self.onset_s: float | None = None
        self.need_break = False   # after a rejected onset: wait for a pause before accepting a new one
        self._quiet = 0
        self.frames = 0
        self.last_t: float | None = None

    # ------------------------------------------------------------------ per-frame features
    def _frame_features(self, fr: np.ndarray):
        spec = np.abs(np.fft.rfft(fr * self._win, NFFT))
        b = spec[self._band] + 1e-9
        p = b ** 2
        level = 10.0 * np.log10(p.sum() / NFFT + 1e-12)
        pf = np.maximum(p, p.max() * 1e-5)  # 50 dB dynamic floor: flatness of what is audible
        flat = float(np.exp(np.mean(np.log(pf))) / np.mean(pf))
        flux = 0.0
        if self._prev_mag is not None:
            flux = float(np.maximum(np.log1p(100 * b) - np.log1p(100 * self._prev_mag), 0).mean())
        self._prev_mag = b
        # harmonicity: normalised autocorrelation peak in the pitch range (Wiener-Khinchin)
        full = np.zeros_like(spec)
        full[self._band] = spec[self._band]
        ac = np.fft.irfft(full ** 2, NFFT)
        harm = float(ac[self._lag_lo:self._lag_hi].max() / (ac[0] + 1e-12)) if ac[0] > 0 else 0.0
        return level, flat, harm, flux

    def _score(self, level, flat, harm, flux) -> float:
        if level < MIN_LEVEL_DB:
            self._hist.append(MIN_LEVEL_DB - 10.0)  # silence is part of the baseline
            return 0.0
        base = float(np.percentile(self._hist, 20)) if len(self._hist) >= 50 else level
        rise = level - base
        s_rise = float(np.clip(rise / RISE_DB, 0.0, 1.0))
        s_flat = 1.0 if FLAT_LO <= flat <= FLAT_HI else 0.0
        s_harm = float(np.clip((harm - HARM_MIN) / (0.75 - HARM_MIN) + 0.5, 0.0, 1.0))
        # all of: louder than the intro baseline, voiced (periodic), neither noise nor a pure tone
        return float(s_flat * np.sqrt(s_rise * s_harm))

    def reject(self) -> None:
        """The last onset was implausible (outside the lyric window): look for the next phrase start."""
        self.onset_s = None
        self.need_break = True
        self._quiet = 0

    def _backtrack(self, t_first: float) -> float:
        """The phrase starts before the score crosses ON (soft attack): walk back over frames that already
        look voiced (score >= BACK_SCORE), at most BACK_S."""
        hist = [(t, sc) for t, sc in self._scores if t <= t_first]
        t0 = t_first
        low = 0
        for t, sc in reversed(hist[:-1]):
            if t_first - t > BACK_S:
                break
            if sc < BACK_SCORE:
                low += 1
                if low > 3:  # more than 30 ms below: the phrase has not started yet
                    break
                continue
            low = 0
            t0 = t
        return t0

    # ------------------------------------------------------------------ streaming
    def push(self, x: np.ndarray, sr: int, media_start_s: float) -> float | None:
        """Feed audio starting at media time media_start_s. Overlapping / repeated audio is skipped by media
        time; a gap or backwards jump (seek) restarts the frame buffer. Returns the sustained onset time once
        found (and keeps returning it), else None."""
        y = to_16k_mono(x, sr)
        if y.size == 0:
            return self.onset_s
        end_t = media_start_s + y.size / SR
        if self._buf_t0 is not None:
            buf_end = self._buf_t0 + self._buf.size / SR
            if media_start_s > buf_end + 0.1 or media_start_s < self._buf_t0 - 0.1:
                self._buf, self._buf_t0 = np.zeros(0, np.float32), None  # discontinuity
            elif end_t <= buf_end:
                return self.onset_s
            else:
                skip = int(round((buf_end - media_start_s) * SR))
                y = y[max(0, skip):]
                media_start_s = buf_end
        if self._buf_t0 is None:
            self._buf_t0 = media_start_s
        self._buf = np.concatenate([self._buf, y])
        n = (self._buf.size - FRAME) // HOP + 1 if self._buf.size >= FRAME else 0
        for k in range(max(0, n)):
            fr = self._buf[k * HOP:k * HOP + FRAME]
            t = self._buf_t0 + k * HOP / SR
            level, flat, harm, flux = self._frame_features(fr)
            sc = self._score(level, flat, harm, flux)
            if self._active:
                self._active = sc >= OFF_SCORE
            else:
                self._active = sc >= ON_SCORE
            if not self._active and level >= MIN_LEVEL_DB:
                self._hist.append(level)  # the baseline learns from non-vocal frames only
            self._recent.append((t, self._active))
            self._scores.append((t, sc))
            self.frames += 1
            self.last_t = t
            if self.need_break:  # an onset must start from a pause (>= BREAK_S without voice)
                self._quiet = 0 if self._active else self._quiet + 1
                if self._quiet >= BREAK_S * 100:
                    self.need_break = False
                    self._recent.clear()
                continue
            if self.onset_s is None and len(self._recent) == self._recent.maxlen:
                act = [tt for tt, a in self._recent if a]
                if len(act) >= SUSTAIN_S * 100:
                    self.onset_s = self._backtrack(act[0])
        if n > 0:
            used = n * HOP
            self._buf = self._buf[used:]
            self._buf_t0 += used / SR
        return self.onset_s


class VocalEnvOnset:
    """Pack path: sustained onset on the separated-vocal (Demucs) dB envelope at 100 fps. Real captures show
    that the MIX features (band level, flatness, harmonicity) often do not change when the singer enters a
    dense mix (median level rise at the true onset about -1 dB in 5 of 8 referenced cases), while the
    separated vocals rise by 15-40 dB. Onset = first active frame of a run with >= 40 of 60 frames at least
    RISE_DB above the rolling 20th percentile of the preceding non-vocal frames."""

    RISE_DB = 12.0

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        self._hist = collections.deque(maxlen=800)
        self._recent = collections.deque(maxlen=60)
        self._next_t: float | None = None
        self.onset_s: float | None = None
        self.need_break = False
        self._quiet = 0
        self._act_t: list = []   # (media t, active) of every frame seen, for activity()

    def reject(self, rearm_s: float | None = None) -> None:
        """Drop the current onset; look for the next phrase start after a pause (or, with rearm_s, also
        after that many seconds of continuous singing)."""
        self.onset_s = None
        self.need_break = True
        self._quiet = 0
        self._rearm_frames = None if rearm_s is None else int(rearm_s * 100)

    def activity(self, t_lo: float, t_hi: float) -> tuple[float, float]:
        """(fraction of frames with voice, coverage 0..1) in [t_lo, t_hi] of media time."""
        fr = [a for t, a in self._act_t if t_lo <= t <= t_hi]
        span = max(1, int(round((t_hi - t_lo) * 100)))
        if not fr:
            return 0.0, 0.0
        return sum(fr) / len(fr), min(1.0, len(fr) / span)

    def push(self, vocal_db: np.ndarray, media_start_s: float, fps: int = 100) -> float | None:
        db = np.asarray(vocal_db, dtype=np.float64)
        for i, x in enumerate(db):
            t = media_start_s + i / fps
            if self._next_t is not None and t < self._next_t - 1e-6:
                continue  # overlapping windows: each media frame once
            self._next_t = t + 1.0 / fps
            if not np.isfinite(x):
                continue
            base = np.percentile(self._hist, 20) if len(self._hist) >= 50 else x
            act = x >= base + self.RISE_DB
            if not act:
                self._hist.append(x)
            self._act_t.append((t, bool(act)))
            if len(self._act_t) > 30000:
                del self._act_t[:10000]
            if self.need_break:
                self._quiet = 0 if act else self._quiet + 1
                rf = getattr(self, "_rearm_frames", None)
                if rf is not None:
                    self._rearm_frames = rf - 1
                if self._quiet >= 50 or (rf is not None and rf <= 0):
                    self.need_break = False
                    self._rearm_frames = None
                    self._recent.clear()
                continue
            self._recent.append((t, act))
            if self.onset_s is None and len(self._recent) == 60:
                a = [tt for tt, v in self._recent if v]
                if len(a) >= 40:
                    self.onset_s = a[0]
        return self.onset_s
