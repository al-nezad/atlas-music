"""Audio-locked lyric timing (PROTOCOL A5): measures how far LRC line starts are from the real vocal
onsets and emits `sync.auto` {track_id, offset_ms, confidence, lines, state}.

Pipeline (own daemon thread, never on the asyncio loop):
  WASAPI loopback (PyAudioWPatch, callback mode) -> rolling ~25 s ring buffer in memory only
  -> every ~8 s: last ~20 s -> vocal envelope (Demucs htdemucs on CUDA; no CUDA: 300-3400 Hz band energy
  of the mix, lower confidence) -> vocal phrase onsets (adaptive threshold + hysteresis)
  -> recording time mapped to media time with the backend clock -> nearest onset per elapsed LRC line in
  [-1.0, +1.5] s -> robust median / MAD -> offset.

Sign convention: delta = vocal onset - LRC line start; positive = vocals later = lyrics must be shown later
(same as the user offset). Privacy: audio is never stored, logged or sent; only per-line deltas (numbers)
are cached.
"""

from __future__ import annotations

import collections
import logging
import os
import threading
import time
from typing import Callable

import numpy as np

from .align import live as align_live

log = logging.getLogger("atlasmusic.backend.autosync")

RING_S = 25.0
WINDOW_S = 20.0
RUN_EVERY_S = 8.0
MIN_WINDOW_S = 10.0
MATCH_LO_S = -1.0
MATCH_HI_S = 1.5
MIN_DELTAS = 4
MAX_MAD_S = 0.35
LOCK_MIN_CONF = 0.6
LOCK_MIN_LINES = 5
LOCK_MAX_MAD_S = 0.15
CONF_MAD_S = 0.30  # confidence falls linearly to 0 at this MAD
MOVE_MIN_MS = 60  # once locked: move only for a confident estimate >= 60 ms away ...
MOVE_RUNS = 2  # ... seen on 2 consecutive runs
MIN_MATCHED_FRAC = 0.5
CLAMP_MS = 1500
EMIT_MIN_CHANGE_MS = 40
FPS = 100  # envelope frames per second
FALLBACK_CONFIDENCE = 0.75  # band-energy fallback can lock only on very clean data
GAP_RESET_S = 0.25  # a capture gap (silence / device hiccup) longer than this restarts the ring
STEP_S = 0.05  # frame-0 time stepping later by more than this = frames lost -> restart the ring
STEP_CALLBACKS = 8  # ... persistently over this many callbacks (one late callback is only latency)
POLL_S = 0.25
IDLE_CLOSE_S = 3.0

# A6 wide (coarse) search
WIDE_CLAMP_MS = 20_000
WIDE_LAG_LO_S = -3.0
WIDE_LAG_HI_MIN_S = 15.0
WIDE_PEAK_MARGIN = 1.15  # peak NCC must beat the best non-adjacent peak by >= 15 %
WIDE_MIN_NCC = 0.2
WIDE_NONADJ_S = 1.0
WIDE_MIN_COVER_S = 12.0
WIDE_DURATION_TRIGGER_MS = 1500
WIDE_ZERO_RUNS = 3
ACT_FPS = 20
MAX_ACT_FRAMES = ACT_FPS * 300

MEASURING, LOCKED, UNAVAILABLE = "measuring", "locked", "unavailable"
PROVISIONAL = "provisional"  # A7
WAITING_VOCALS = "waiting_vocals"  # A9 intro gate
GATE_EARLY_S = 3.0           # onset window starts this long before the first LRC line
GATE_LATE_S = 5.0            # ... and ends this long after lrc_first + max(D, 0)
GATE_FAILSAFE_S = 8.0        # release with album timing at lrc_first + max(D, 0) + this
GATE_COARSE_AFTER_S = 3.0    # with the pack: first coarse alignment this long after the onset
GATE_MV_EXTRA_S = 15.0       # MV-titled media: window / failsafe extended (album timing on an MV with intro)
GATE_LINE1_EARLY_S = 1.0     # with the pack, an onset releases alone only if within [-1.0, +1.5] s of line 1
GATE_LINE1_LATE_S = 1.5
GATE_LINE1_EARLY_MV_S = 0.2  # MV-titled: an onset may precede line 1 by at most 0.2 s
GATE_D_SIGNIFICANT_S = 3.0   # ... or, when the media is > 3 s longer than the LRC, within +-3 s of that gap
GATE_D_AGREE_S = 3.0
# The mix-feature (no-pack) gate could not hear singers entering dense mixes on real captures (no-onset 7/9,
# late P90 23 s): off by default. The pack path uses the separated-vocal onset.
CORE_GATE = os.environ.get("ATLASMUSIC_CORE_GATE", "0") == "1"
GATE_PHON_CHECK = True       # pack path: an onset must match lines 1-2 phonetically (when posteriors exist)
GATE_PHON_MIN_Z = 2.0
GATE_PHON_SEARCH_S = 2.0      # the line-1 phonetic match is searched +-2 s around an onset
GATE_REARM_S = 3.0            # after a rejected onset inside continuous singing: look again after 3 s
GATE_L1_UNRELIABLE_S = 2.0      # MV with LRC line 1 before 2 s: line-1 time is not evidence
GATE_L1_SEARCH_S = 40.0         # ... search the first sung phrase up to max(D, 0) + 40 s
GATE_MV_SILENT_FRAC = 0.2       # MV, no gap: < 20 % voiced frames around line 1 = an intro the LRC lacks
GATE_MV_SMALLGAP_HOLD_S = 3.0  # MV-titled, D <= 3 s: failsafe at line 1 + 3 s
GATE_D_LAG_S = 1.0             # D-only release is a guess (duration gap): bias it a full second late
GATE_D_FOLLOW_S = 8.0          # after a D-only release, a later sung phrase still moves the offset later
GATE_D_RELEASE_PAD_S = 0.5     # D > 3 s: release at line 1 + D + 0.5 s with the duration-gap offset D
GATE_NORMAL_HOLD_S = 1.0     # pack, normal upload (D <= 3 s, not MV-titled): failsafe at line 1 + 1.0 s
GATE_NOPACK_HOLD_S = 3.0     # core only, no long intro expected: hold at most this past the first line
GATE_RELEASE_LAG_S = 0.3     # release late, never early: the user's #1 complaint is lyrics before the singer
_MV_WORDS = ("official video", "music video", "official mv", " mv", "(mv)", "[mv]", "videoclip", "video clip")
UNAVAILABLE_REASONS = ("pack_absent", "unsupported_gpu", "no_timing", "disabled", "error", "unverified")
# A8 schedule (seconds between analysis runs, 'on' mode) and lifecycle
CADENCE_SEARCH_S = 3.0        # no estimate yet
CADENCE_PROVISIONAL_S = 6.0   # provisional / cached offset being verified
CADENCE_LOCKED_S = 20.0
CADENCE_STRONG_S = 30.0       # locked with confidence >= 0.9
VISIBLE_IDLE_S = 120.0        # worker idle timeout while visible
HIDDEN_GRACE_S = {"performance": 120.0, "balanced": 45.0, "battery": 20.0}


# ====================================================================== pure signal processing

def envelope_db(wave: np.ndarray, sr: int) -> np.ndarray:
    """RMS envelope (30 ms centred window) at FPS frames/s, in dB."""
    wave = np.asarray(wave, dtype=np.float32)
    hop = max(1, int(sr / FPS))
    w = hop * 3
    if wave.size < w:
        return np.zeros(0)
    e = np.sqrt(np.maximum(np.convolve(wave.astype(np.float64) ** 2, np.ones(w) / w, "same")[::hop], 0.0))
    return 20.0 * np.log10(e + 1e-6)


def band_envelope_db(mono: np.ndarray, sr: int, lo: float = 300.0, hi: float = 3400.0) -> np.ndarray:
    """Fallback without separation: energy of the vocal band of the mix at FPS frames/s, in dB."""
    mono = np.asarray(mono, dtype=np.float32)
    hop = max(1, int(sr / FPS))
    n = 2048
    if mono.size < n:
        return np.zeros(0)
    frames = 1 + (mono.size - n) // hop
    idx = np.arange(n)[None, :] + hop * np.arange(frames)[:, None]
    spec = np.abs(np.fft.rfft(mono[idx] * np.hanning(n).astype(np.float32), axis=1)) ** 2
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    band = (freqs >= lo) & (freqs <= hi)
    e = spec[:, band].sum(axis=1) / n
    out = 10.0 * np.log10(e + 1e-12)
    pad = n // (2 * hop)  # centre frames like envelope_db
    return np.concatenate([np.full(pad, out[0] if out.size else -120.0), out])


REFINE_FRAC = 0.2  # onset refined back to where the amplitude first exceeds 20 % of the local peak
REFINE_BACK_S = 0.06  # caps the correction: larger walks catch breaths and spread the deltas
REFINE_PEAK_S = 0.3


def refine_onset(lin: np.ndarray, i: int, fps: int = FPS) -> int:
    """Move a threshold-crossing onset back to the start of the energy rise (removes the late bias of a
    50 %-of-range crossing): earliest frame within REFINE_BACK_S whose amplitude is >= 20 % of the peak in
    the following REFINE_PEAK_S."""
    peak = float(lin[i:i + int(REFINE_PEAK_S * fps) + 1].max())
    j, lim = i, max(0, i - int(REFINE_BACK_S * fps))
    # walk back only along the rising edge (amplitude keeps falling as we go back); a plateau or bump
    # before it is a breath / bleed, not this phrase
    while j > lim and lin[j - 1] >= REFINE_FRAC * peak and lin[j - 1] <= lin[j] * 1.02:
        j -= 1
    return j


def detect_onsets(db: np.ndarray, fps: int = FPS, *, on_frac: float = 0.5, off_frac: float = 0.3,
                  min_range_db: float = 6.0, min_gap_s: float = 0.25, min_len_s: float = 0.12,
                  hang_s: float = 0.15, refine: bool = True) -> np.ndarray:
    """Vocal *phrase* onsets (seconds from the start of `db`).

    Adaptive thresholds from the window's own level distribution (floor = 20th, top = 95th percentile);
    hysteresis: a phrase starts when the level reaches floor + on_frac*range and ends only after it stays
    below floor + off_frac*range for `hang_s`. An onset counts if the phrase lasts >= min_len_s and follows
    >= min_gap_s of inactivity (so syllables inside a phrase are not onsets). No usable dynamic range
    (instrumental / silence) -> no onsets."""
    db = np.asarray(db, dtype=np.float64)
    if db.size < fps:
        return np.zeros(0)
    floor, top = np.percentile(db, 20), np.percentile(db, 95)
    if not np.isfinite(floor) or top - floor < min_range_db:
        return np.zeros(0)
    thr_on = floor + on_frac * (top - floor)
    thr_off = floor + off_frac * (top - floor)
    min_gap, min_len, hang = int(min_gap_s * fps), int(min_len_s * fps), int(hang_s * fps)
    onsets = []
    active = False
    last_off = -10 ** 9
    below = 0
    act_start = cand = 0
    for i, x in enumerate(db):
        if not active:
            if x >= thr_on:
                active, below, act_start = True, 0, i
                cand = i if i - last_off >= min_gap else -1
        elif x < thr_off:
            below += 1
            if below >= hang:
                end = i - below
                if cand >= 0 and end - act_start >= min_len:
                    onsets.append(cand)
                active, last_off = False, end
        else:
            below = 0
    if active and cand >= 0 and db.size - act_start >= min_len:
        onsets.append(cand)
    if refine and onsets:
        lin = 10.0 ** (db / 20.0)
        onsets = [refine_onset(lin, i, fps) for i in onsets]
    return np.asarray(onsets, dtype=np.float64) / fps


def match_lines(starts_s: np.ndarray, onsets_s: np.ndarray, lo: float = MATCH_LO_S,
                hi: float = MATCH_HI_S) -> dict[int, float]:
    """{line index: onset - line start} for the nearest onset inside [start+lo, start+hi]."""
    out = {}
    onsets_s = np.asarray(onsets_s, dtype=np.float64)
    for i, s in enumerate(starts_s):
        if s is None or not np.isfinite(s):
            continue
        c = onsets_s[(onsets_s > s + lo) & (onsets_s < s + hi)]
        if c.size:
            out[i] = float(c[np.argmin(np.abs(c - s))] - s)
    return out


class OffsetEstimator:
    """Per-track accumulation of line deltas with robust (median / MAD) gating."""

    def __init__(self, method_factor: float = 1.0, clamp_ms: int = CLAMP_MS):
        self.deltas: dict[int, float] = {}
        self.eligible: set[int] = set()
        self.method_factor = method_factor
        self.clamp_ms = clamp_ms

    def seed(self, deltas: dict[int, float], eligible: int | None = None) -> None:
        for k, v in deltas.items():
            self.deltas[int(k)] = float(v)
            self.eligible.add(int(k))
        if eligible:
            self.eligible.update(range(int(eligible)))

    def add(self, eligible: set[int], matches: dict[int, float]) -> None:
        self.eligible |= set(eligible)
        for k, v in matches.items():
            self.deltas[k] = v  # newest measurement of a line wins

    def estimate(self) -> tuple[str, int, float, int]:
        """(state, offset_ms, confidence, lines_used)."""
        if not self.deltas:
            return MEASURING, 0, 0.0, 0
        d = np.array(list(self.deltas.values()))
        med = float(np.median(d))
        mad = float(np.median(np.abs(d - med)))
        keep = d[np.abs(d - med) <= max(3.0 * 1.4826 * mad, 0.15)]  # reject outliers (wrong onset matched)
        if keep.size:
            med = float(np.median(keep))
            mad = float(np.median(np.abs(keep - med)))
        n = int(keep.size)
        frac = len(self.deltas) / max(1, len(self.eligible))
        offset = int(max(-self.clamp_ms, min(self.clamp_ms, round(med * 1000))))
        conf = (self.method_factor * min(1.0, n / 8.0) * max(0.0, 1.0 - mad / CONF_MAD_S)
                * min(1.0, frac / 0.75))
        self.last_mad = mad
        # lockable only when the estimate is clearly trustworthy (user report: noisy locks moved lyrics
        # 0.7 s around): conf >= 0.6, n >= 5, MAD <= 150 ms, >= 50 % of elapsed lines matched
        locked = (conf >= LOCK_MIN_CONF and n >= LOCK_MIN_LINES and mad <= LOCK_MAX_MAD_S
                  and frac >= MIN_MATCHED_FRAC)
        return (LOCKED if locked else MEASURING), offset, round(float(conf), 3), n


# ====================================================================== separation

class VocalEnvelope:
    """Lazy Demucs htdemucs on CUDA; CPU fallback = band energy; import failure -> unavailable."""

    def __init__(self):
        self.mode: str | None = None  # "cuda" | "fallback" | "unavailable"
        self._model = None
        self._torch = None
        self.last_ms = 0.0
        self.peak_mib = 0.0

    def load(self) -> str:
        if self.mode is not None:
            return self.mode
        try:
            import torch
            self._torch = torch
            if not torch.cuda.is_available():
                self.mode = "fallback"
                return self.mode
            # weights are cached locally: never contact huggingface.co from the app (privacy, no network)
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            from demucs.pretrained import get_model
            model = get_model("htdemucs")
            model.to("cuda").eval()
            self._model = model
            self.mode = "cuda"
        except Exception as e:  # torch / demucs missing or broken
            log.warning("vocal separation unavailable: %s", type(e).__name__)
            self.mode = "unavailable"
        return self.mode

    def envelope(self, x: np.ndarray, sr: int) -> tuple[np.ndarray, str]:
        """x: (channels, n) float32 -> (dB envelope at FPS, mode)."""
        mode = self.load()
        t0 = time.perf_counter()
        mono = x.mean(axis=0) if x.ndim == 2 else x
        if mode == "fallback":
            env = band_envelope_db(mono, sr)
        elif mode == "cuda":
            env = self._demucs(x, sr)
        else:
            env = np.zeros(0)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return env, mode

    def _demucs(self, x: np.ndarray, sr: int) -> np.ndarray:
        torch = self._torch
        from demucs.apply import apply_model
        import torchaudio

        model = self._model
        if x.ndim == 1:
            x = np.stack([x, x])
        if x.shape[0] == 1:
            x = np.concatenate([x, x])
        x = x[:2]
        t = torch.from_numpy(np.ascontiguousarray(x, dtype=np.float32))
        if sr != model.samplerate:
            t = torchaudio.functional.resample(t, sr, model.samplerate)
        torch.cuda.reset_peak_memory_stats()
        with torch.inference_mode():
            out = apply_model(model, t.unsqueeze(0).to("cuda"), device="cuda", split=True, overlap=0.1,
                              progress=False)[0]
            vocals = out[model.sources.index("vocals")].mean(0).float().cpu().numpy()
        self.peak_mib = torch.cuda.max_memory_allocated() / 2 ** 20
        del out
        torch.cuda.empty_cache()  # keep the resident footprint small between runs
        return envelope_db(vocals, model.samplerate)


def activity(db: np.ndarray) -> np.ndarray:
    """Soft vocal activity 0..1 from a dB envelope (window-adaptive, same thresholds as detect_onsets)."""
    db = np.asarray(db, dtype=np.float64)
    if db.size == 0:
        return db
    floor, top = np.percentile(db, 20), np.percentile(db, 95)
    if not np.isfinite(floor) or top - floor < 6.0:
        return np.zeros_like(db)
    lo, hi = floor + 0.3 * (top - floor), floor + 0.5 * (top - floor)
    return np.clip((db - lo) / max(hi - lo, 1e-6), 0.0, 1.0)


def singing_mask(starts_s, ends_s, t: np.ndarray) -> np.ndarray:
    """1 where an LRC line is being sung (start .. start + 85 % of its span, at most 8 s), else 0."""
    m = np.zeros(t.size)
    for s, e in zip(starts_s, ends_s):
        e = s + min(max(0.3, 0.85 * (e - s)), 8.0)
        m[(t >= s) & (t < e)] = 1.0
    return m


def coarse_lag(act_t: np.ndarray, act_v: np.ndarray, starts_s, ends_s, lag_hi_s: float,
               lag_lo_s: float = WIDE_LAG_LO_S) -> tuple[float | None, float, float]:
    """NCC of vocal activity vs the LRC singing mask over lags; returns (lag s or None, peak, runner-up).
    Positive lag = vocals later than the LRC (lyrics must be shown later)."""
    if act_t.size < WIDE_MIN_COVER_S * ACT_FPS or np.std(act_v) < 1e-3:
        return None, 0.0, 0.0
    a = act_v - act_v.mean()
    na = np.sqrt(np.sum(a * a))
    lags = np.arange(lag_lo_s, lag_hi_s + 1e-9, 1.0 / ACT_FPS)
    ncc = np.full(lags.size, -1.0)
    for k, lag in enumerate(lags):
        m = singing_mask(starts_s, ends_s, act_t - lag)
        mm = m - m.mean()
        nm = np.sqrt(np.sum(mm * mm))
        if nm > 1e-6 and na > 1e-6:
            ncc[k] = float(np.sum(a * mm) / (na * nm))
    best = int(np.argmax(ncc))
    peak = float(ncc[best])
    far = np.abs(lags - lags[best]) >= WIDE_NONADJ_S
    runner = float(ncc[far].max()) if far.any() else -1.0
    ok = peak >= WIDE_MIN_NCC and (runner <= 0 or peak >= WIDE_PEAK_MARGIN * runner)
    return (float(lags[best]) if ok else None), peak, runner


def analyze(x: np.ndarray, sr: int, media_start_s: float, starts_s: list[float],
            separator: VocalEnvelope, shift_s: float = 0.0) -> tuple[set[int], dict[int, float], str, np.ndarray]:
    """One analysis window. Lines are expected at start + shift_s. Returns (eligible line indexes,
    matches as total deltas incl. the shift, mode, dB envelope)."""
    dur = x.shape[-1] / sr
    env, mode = separator.envelope(x, sr)
    if mode == "unavailable" or env.size == 0:
        return set(), {}, mode, np.zeros(0)
    onsets = detect_onsets(env) + media_start_s
    lo, hi = media_start_s - MATCH_LO_S, media_start_s + dur - MATCH_HI_S  # whole search range inside window
    shifted = [s + shift_s for s in starts_s]
    eligible = {i for i, s in enumerate(shifted) if lo <= s <= hi}
    sub = np.array([shifted[i] if i in eligible else np.nan for i in range(len(shifted))])
    matches = {i: d + shift_s for i, d in match_lines(sub, onsets).items()}
    return eligible, matches, mode, env


def _default_separator():
    from .align.sepworker import SeparatorProcess
    return SeparatorProcess()


# ====================================================================== capture ring

class _Ring:
    """Rolling float32 buffer with wall-clock timing of every callback (in memory only).

    Frames are only ever treated as continuous inside one *contiguous segment*. The ring restarts (drops
    everything before) when the timeline breaks, so a snapshot never spans a break:
      - wall gap: a callback arrives > GAP_RESET_S later than its frames allow (silence / device stop);
      - frame drop: the frame-0 time implied by recent callbacks (wall - frames / sr; callbacks are late,
        never early) is > STEP_S later than in the preceding seconds, persistently over STEP_CALLBACKS
        callbacks (input frames were lost, e.g. a stalled interpreter; QA saw 1.9 s lost while a model
        loaded in-process: stamping later frames with the old time base shifted vocals 1.9 s early);
      - the host reports an input overflow (frames discarded by the driver)."""

    def __init__(self, sr: int, channels: int, seconds: float = RING_S):
        self.sr, self.ch = sr, channels
        self.size = int(sr * seconds)
        self.buf = np.zeros((self.size, channels), dtype=np.float32)
        self.total = 0  # frames written since reset
        self.marks: collections.deque = collections.deque(maxlen=200)  # (frames_total, wall_ms)
        self.lock = threading.Lock()
        self.gaps = self.steps = self.overflows = 0

    def reset(self) -> None:
        with self.lock:
            self._reset()

    def _reset(self) -> None:
        self.total = 0
        self.marks.clear()

    def _stepped(self) -> bool:
        if len(self.marks) < STEP_CALLBACKS + 4:
            return False
        bases = [w - f / self.sr * 1000 for f, w in self.marks]
        recent = min(bases[-STEP_CALLBACKS:])
        older = min(bases[:-STEP_CALLBACKS])
        return recent - older > STEP_S * 1000

    def write(self, data: bytes, wall_ms: float, overflow: bool = False) -> None:
        a = np.frombuffer(data, dtype=np.float32)
        n = a.size // self.ch
        if n <= 0:
            return
        a = a[: n * self.ch].reshape(n, self.ch)
        with self.lock:
            if overflow:
                self.overflows += 1
                self._reset()
            if self.marks:
                last_frames, last_wall = self.marks[-1]
                expected = last_wall + n / self.sr * 1000
                if wall_ms - expected > GAP_RESET_S * 1000:  # silence gap: timeline broken, restart
                    self.gaps += 1
                    self._reset()
            if n >= self.size:
                a = a[-self.size:]
                n = self.size
            pos = self.total % self.size
            first = min(n, self.size - pos)
            self.buf[pos:pos + first] = a[:first]
            if n > first:
                self.buf[: n - first] = a[first:]
            self.total += n
            self.marks.append((self.total, wall_ms))
            if self._stepped():  # frames were lost a few callbacks ago: keep only what follows
                self.steps += 1
                self._reset()
                self.buf[:n] = a[-n:] if n <= self.size else a[-self.size:]
                self.total = n
                self.marks.append((n, wall_ms))

    def snapshot(self, seconds: float) -> tuple[np.ndarray, float] | None:
        """(channels, n) copy of the newest `seconds` and the wall time (ms) of its first frame."""
        with self.lock:
            avail = min(self.total, self.size)
            n = min(avail, int(seconds * self.sr))
            if n <= 0 or not self.marks:
                return None
            end = self.total
            idx = (np.arange(end - n, end) % self.size)
            x = self.buf[idx].T.copy()
            # callbacks arrive late, never early: the least-delayed mark gives the best timing
            t_end = min(w - (f - end) / self.sr * 1000 for f, w in self.marks)
        return x, t_end - n / self.sr * 1000


# ====================================================================== AutoSync

class AutoSync:
    def __init__(self, emit: Callable[[str, dict | None], None], get_track_lines: Callable[[], dict | None], *,
                 store: Callable[[str, dict], None] | None = None, separator: VocalEnvelope | None = None,
                 capture: bool = True, now_ms: Callable[[], float] = lambda: time.time() * 1000,
                 on_switch: Callable[[str, dict], None] | None = None,
                 store_align: Callable[[str, dict], None] | None = None):
        """get_track_lines() -> None or {"track_id", "starts_ms": [int] | None, "key": str | None,
        "cached": {"offset_ms","confidence","lines","deltas"} | None}. store(key, record) persists a lock."""
        self._emit_cb = emit
        self._get = get_track_lines
        self._on_switch = on_switch  # (track_id, alternative) -> service shows that lyrics version
        self._store_align = store_align  # (key, record) -> A8 alignment cache
        self._align_key: str | None = None
        self._visible = True
        self._profile = "balanced"
        self._kick = False
        self._intro: dict | None = None      # A9 intro gate for the current track
        self._kick_intro = False
        self._onset_offset_ms: int | None = None
        self._onset_reason = "vocal_onset"
        self._agree = None
        self._unverified = False
        from .align.vocal_gate import VocalEnvOnset, VocalOnsetGate
        self._vgate = VocalOnsetGate()     # core (no pack): mix features
        self._venv = VocalEnvOnset()       # pack: separated-vocal envelope
        self._store = store
        # Demucs runs in a worker process (backend.align.sepworker): the app process never imports torch
        self._sep = separator if separator is not None else _default_separator()
        self._capture = capture
        self._now = now_ms
        self._enabled = True
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._clock: collections.deque = collections.deque(maxlen=64)
        self._ring: _Ring | None = None
        # per-track state (thread-owned)
        self._tid: str | None = None
        self._key: str | None = None
        self._est = OffsetEstimator()
        self._last_emit: dict | None = None
        self._last_run = 0.0
        self.runs: list[dict] = []  # timings for diagnostics (numbers only)
        self.coarse: list[dict] = []
        self._act: dict[int, float] = {}  # media frame (ACT_FPS) -> vocal activity, current track only
        self._lag_s: float | None = None
        self._wide = False
        self._lag_hi_s = WIDE_LAG_HI_MIN_S
        self._zero_runs = 0
        self._locked_ms: int | None = None
        self._stored_ms: int | None = None
        self._pending = 0
        # sync-v2 global aligner (ATLASMUSIC_ALIGN=on|shadow|off, default on)
        from .align.live import AlignLive
        self._align = AlignLive()
        self._gen = 0
        self._align_emitting = False

    # ------------------------------------------------------------------ public hooks (thread-safe)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), name="atlasmusic-autosync",
                                            daemon=True)
            self._thread.start()

    def signal_stop(self) -> None:
        """Ask the thread to stop without waiting (lets the caller stop other threads in parallel)."""
        self._stop.set()

    def stop(self, timeout: float = 1.5) -> None:
        """Idempotent. Waits up to `timeout`; a Demucs run in progress finishes in the background (daemon)."""
        with self._lock:
            t, self._thread = self._thread, None
            self._stop.set()
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
        halt = getattr(self._sep, "stop", None)
        if halt is not None and (t is None or not t.is_alive()):
            try:
                halt()  # app exit: never leave the separation worker behind
            except Exception:
                pass

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def on_clock(self, payload: dict | None) -> None:
        if payload:
            self._clock.append(dict(payload))
            if payload.get("kind") == "snap" and payload.get("track_id") == self._tid:
                self._kick = True  # seek / resume: re-measure soon (event-triggered schedule)
                self._kick_intro = True

    def set_visible(self, visible: bool) -> None:
        """A8: hidden -> no new inference at once; the worker is terminated after the profile's grace."""
        self._visible = bool(visible)
        self._apply_worker_grace()

    def set_power_profile(self, profile: str) -> None:
        self._profile = profile if profile in HIDDEN_GRACE_S else "balanced"
        self._apply_worker_grace()

    def _apply_worker_grace(self) -> None:
        sep = self._sep
        if hasattr(sep, "_idle_s"):
            sep._idle_s = HIDDEN_GRACE_S[self._profile] if not self._visible else VISIBLE_IDLE_S

    def _cadence(self) -> float | None:
        """Seconds between analysis runs (A8 confidence-driven schedule); None = no inference now."""
        if not self._visible:
            return None
        if self._align.mode != "on":
            return align_live.SPARSE_EVERY_S if self._align.sparse() else RUN_EVERY_S
        res = self._align.result
        locked = res is not None and res.ok
        if self._profile == "battery" and locked:
            return None  # battery: inference only until the first lock
        if locked:
            conf = max((sg.conf for sg in res.segments if sg.locked), default=0.0)
            return CADENCE_STRONG_S if conf >= 0.9 else CADENCE_LOCKED_S
        if (res is not None and res.provisional) or self._align.cached is not None:
            return CADENCE_PROVISIONAL_S
        return CADENCE_SEARCH_S

    # ------------------------------------------------------------------ media-time mapping

    def media_time_s(self, wall_ms: float) -> float | None:
        """Media position (s) at a wall time, from the newest playing clock anchored at or before it."""
        cands = [c for c in list(self._clock) if c.get("track_id") == self._tid]
        best = None
        for c in cands:
            if c["anchor_unix_ms"] <= wall_ms + 1 and (best is None or c["seq"] > best["seq"]):
                best = c
        if best is None and cands:
            best = min(cands, key=lambda c: c["anchor_unix_ms"])
        if best is None or best.get("status") != "playing":
            return None
        return (best["position_ms"] + (wall_ms - best["anchor_unix_ms"]) * float(best.get("rate") or 1.0)) / 1000

    def _usable_start_ms(self, start_ms: float, end_ms: float) -> float | None:
        """Trim the window to after the last discontinuity (snap = seek/pause/resume/track change)."""
        cl = [c for c in list(self._clock) if c.get("track_id") == self._tid]
        if not cl:
            return None
        for c in cl:
            if start_ms <= c["anchor_unix_ms"] <= end_ms and (c.get("kind") == "snap" or c.get("status") != "playing"):
                start_ms = max(start_ms, c["anchor_unix_ms"] + 500)
        latest = max(cl, key=lambda c: c["seq"])
        if latest.get("status") != "playing":
            return None
        return start_ms

    # ------------------------------------------------------------------ analysis step (also used by tests)

    def _accumulate(self, env: np.ndarray, media_start_s: float) -> None:
        act = activity(env)
        step = FPS // ACT_FPS
        k = act.size // step
        if k == 0:
            return
        act = act[: k * step].reshape(k, step).mean(axis=1)
        base = int(round(media_start_s * ACT_FPS))
        for i, v in enumerate(act):
            self._act[base + i] = float(v)
        if len(self._act) > MAX_ACT_FRAMES:
            for key in sorted(self._act)[: len(self._act) - MAX_ACT_FRAMES]:
                del self._act[key]

    def _try_coarse(self, starts_s: list[float], ends_s: list[float]) -> None:
        keys = np.array(sorted(self._act))
        t = keys / ACT_FPS
        v = np.array([self._act[k] for k in keys])
        lag, peak, runner = coarse_lag(t, v, starts_s, ends_s, self._lag_hi_s)
        log.info("autosync wide search: lag=%s peak=%.2f runner-up=%.2f (%.0f s of audio)",
                 "none" if lag is None else f"{lag:+.2f}s", peak, runner, t.size / ACT_FPS)
        self.coarse.append({"lag_s": lag, "peak": round(peak, 3), "runner_up": round(runner, 3)})
        if lag is not None:
            self._lag_s = lag
            self._est = OffsetEstimator(clamp_ms=WIDE_CLAMP_MS)  # fine deltas around the new lag

    def process_window(self, x: np.ndarray, sr: int, media_start_s: float, starts_ms: list[int],
                       ends_ms: list[int] | None = None) -> dict | None:
        starts_s = [s / 1000.0 for s in starts_ms]
        ends_s = [e / 1000.0 for e in ends_ms] if ends_ms else starts_s[1:] + [starts_s[-1] + 5.0]
        t0 = time.perf_counter()
        gen = self._gen
        eligible, matches, mode, env = analyze(x, sr, media_start_s, starts_s, self._sep, self._lag_s or 0.0)
        if mode == "unavailable":
            return self._publish(UNAVAILABLE, 0, 0.0, 0, reason=self._sep_reason() or "error")
        if (self._intro is not None and self._intro["state"] == "waiting" and mode == "cuda" and env.size):
            self._venv.push(env, media_start_s)  # A9 pack path: onset on the separated vocals
        if self._align.active and mode == "cuda" and env.size:
            # same Demucs envelope feeds the global aligner (no extra GPU work)
            self._align.add_window(gen, env, getattr(self._sep, "last_onset", None), media_start_s,
                                   getattr(self._sep, "last_phon", None))
        self._accumulate(env, media_start_s)
        if self._wide and self._lag_s is None:
            self._try_coarse(starts_s, ends_s)
            if self._lag_s is not None:  # re-match this window around the coarse lag
                onsets = detect_onsets(env) + media_start_s
                lo, hi = media_start_s - MATCH_LO_S, media_start_s + x.shape[-1] / sr - MATCH_HI_S
                shifted = [s + self._lag_s for s in starts_s]
                eligible = {i for i, s in enumerate(shifted) if lo <= s <= hi}
                sub = np.array([shifted[i] if i in eligible else np.nan for i in range(len(shifted))])
                matches = {i: d + self._lag_s for i, d in match_lines(sub, onsets).items()}
        self._est.method_factor = 1.0 if mode == "cuda" else FALLBACK_CONFIDENCE
        if len(eligible) >= 2:
            self._est.add(eligible, matches)
        state, off, conf, n = self._est.estimate()
        state, off = self._gate(state, off, conf)
        if not self._wide and state == MEASURING and conf < 0.2 and len(eligible) >= 2:
            self._zero_runs += 1
            if self._zero_runs >= WIDE_ZERO_RUNS:
                log.info("autosync: fine matching found nothing for %d runs -> wide search", self._zero_runs)
                self._wide = True
        self.runs.append({"mode": mode, "sep_ms": round(self._sep.last_ms), "total_ms":
                          round((time.perf_counter() - t0) * 1000), "eligible": len(eligible),
                          "matched": len(matches), "state": state, "offset_ms": off, "mad_gpu_mib":
                          round(self._sep.peak_mib), **self._ring_stats()})
        log.info("autosync run: %s sep=%d ms eligible=%d matched=%d -> %s %+d ms conf=%.2f n=%d",
                 mode, self._sep.last_ms, len(eligible), len(matches), state, off, conf, n)
        media_now = media_start_s + x.shape[-1] / sr
        align_res = None
        if self._align.active:
            try:
                align_res = self._align.run(gen, media_now, {"state": state, "offset_ms": off, "conf": conf, "n": n})
            except Exception as e:  # the experimental engine must never break the baseline
                log.warning("align run failed: %s", type(e).__name__)
            if self._store_align is not None and self._align_key and self._align.mode == "on":
                cr = self._align.cache_record()
                if cr is not None and cr[0] != self._align.stored_sig:
                    self._align.stored_sig = cr[0]
                    try:
                        self._store_align(self._align_key, cr[1])
                    except Exception as e:
                        log.warning("align cache store failed: %s", type(e).__name__)
            req = self._align.switch_request
            if req is not None and self._align.mode == "on" and self._on_switch is not None and self._tid:
                self._align.switch_request = None
                log.info("align: switching lyrics version to #%s (fits the audio, shown one does not)",
                         req.get("lrclib_id"))
                try:
                    self._on_switch(self._tid, req)
                except Exception as e:
                    log.warning("version switch failed: %s", type(e).__name__)
        if self._align.mode == "on":
            # the legacy estimator never locks on its own in 'on' mode (it false-locks edited music
            # videos): without an engine result the app shows offset 0 / measuring
            self._legacy_now = (state, off, conf, n)
            if self._intro is not None and self._intro["state"] == "waiting" and                     self._align.offset_now(media_now) is None:
                return None  # A9: the intro gate owns the state until a release rule applies
            out = self._align_publish(media_now)
            if (out is not None or self._align.offset_now(media_now) is not None or self._onset_offset_ms is not None):
                return out  # engine / vocal onset owns the state (None = deduplicated, NOT "no estimate")
            held = self._agree is not None and abs(self._agree[0] - off) <= EMIT_MIN_CHANGE_MS * 4
            if state == LOCKED and (held or self._align.agrees_with(off, media_now)):
                # combined estimate: the phrase-onset estimator's lock, confirmed by the engine's own
                # (not yet locked) estimate -> shown as provisional; neither alone is enough
                self._align_emitting = True
                self._agree = (off, conf, n)  # the poll-loop publisher keeps showing it (no flip-flop)
                return self._publish(PROVISIONAL, off, conf, n)
            self._agree = None
            if self._align_emitting:
                return self._publish(*self._idle())
            return self._publish(*self._idle())
        changed = self._locked_ms is not None and (self._stored_ms != self._locked_ms)
        out = self._publish(state, off, conf, n)
        if state == LOCKED and changed and self._store and self._key:
            self._stored_ms = self._locked_ms
            try:
                self._store(self._key, {"offset_ms": off, "confidence": conf, "lines": n,
                                        "deltas": {str(k): round(v, 4) for k, v in self._est.deltas.items()}})
            except Exception as e:
                log.warning("autosync store failed: %s", type(e).__name__)
        return out

    def _align_publish(self, media_now_s: float | None) -> dict | None:
        """'on' mode: the engine's offset for the segment at the playback position (locked / provisional).
        Called after each analysis run AND from the poll loop, so segment crossings and seeks apply within
        ~0.25 s, not at the next Demucs window. When the engine has nothing trustworthy after having emitted,
        the legacy (gated) estimate takes over: its lock, else offset 0 / measuring (A7 rejection rule)."""
        if media_now_s is None:
            return None
        now = self._align.offset_now(media_now_s)
        if now is not None:
            self._align_emitting = True
            st = LOCKED if now[3] == "locked" else PROVISIONAL
            if st == PROVISIONAL and self._onset_offset_ms is not None and now[0] < self._onset_offset_ms:
                # A9: a provisional estimate never shows lyrics earlier than the measured vocal onset
                return self._publish(PROVISIONAL, self._onset_offset_ms, 0.5, 0, reason=self._onset_reason)
            return self._publish(st, now[0], now[1], now[2])
        if self._agree is not None:  # legacy lock confirmed by the engine's estimate (see process_window)
            return self._publish(PROVISIONAL, self._agree[0], self._agree[1], self._agree[2])
        if self._onset_offset_ms is not None:  # A9: the vocal-onset estimate until the engine has one
            return self._publish(PROVISIONAL, self._onset_offset_ms, 0.5, 0, reason=self._onset_reason)
        if self._align_emitting:  # engine lost / rejected its estimate: offset 0 (A7), never a legacy lock
            return self._publish(*self._idle())
        return None

    def _ring_stats(self) -> dict:
        r = self._ring
        if r is None:
            return {}
        return {"ring_gaps": r.gaps, "ring_steps": r.steps, "ring_overflows": r.overflows}

    def _gate(self, state: str, off: int, conf: float) -> tuple[str, int]:
        """Lock / hysteresis: unlocked -> (measuring, 0), never a noisy value; locked -> the locked offset,
        which moves only after MOVE_RUNS consecutive confident estimates >= MOVE_MIN_MS away."""
        if self._locked_ms is None:
            if state == LOCKED:
                self._locked_ms, self._pending = off, 0
                return LOCKED, off
            return MEASURING, 0
        if state == LOCKED and abs(off - self._locked_ms) >= MOVE_MIN_MS:
            self._pending += 1
            if self._pending >= MOVE_RUNS:
                self._locked_ms, self._pending = off, 0
        else:
            self._pending = 0
        return LOCKED, self._locked_ms

    # ------------------------------------------------------------------ A9 intro gate

    def _setup_intro(self, info: dict | None) -> None:
        self._intro = None
        self._onset_offset_ms = None
        self._onset_reason = "vocal_onset"
        self._agree = None
        self._unverified = False
        self._vgate.reset()
        self._venv.reset()
        if not info or not info.get("starts_ms") or not self._enabled or not self._capture:
            return  # privacy: auto_sync off -> no capture, no gate
        if self._sep_reason() is not None and not CORE_GATE:
            return  # without the pack: no intro gate (LRC timing + manual offset); ATLASMUSIC_CORE_GATE=1 enables
        lrc_first = info["starts_ms"][0] / 1000.0
        hints = info.get("hints") or {}
        md, ld = info.get("media_duration_ms"), hints.get("lrc_duration_ms")
        if not ld and info.get("ends_ms"):
            ld = info["ends_ms"][-1]
        D = (md - ld) / 1000.0 if md and ld else 0.0
        title = (info.get("title") or "").lower()
        mv = any(w in title for w in _MV_WORDS)
        dpos = max(D, 0.0)
        extra = GATE_MV_EXTRA_S if mv else 0.0  # MV: + 20 s / + 23 s instead of + 5 s / + 8 s
        failsafe = lrc_first + dpos + GATE_FAILSAFE_S + extra
        failsafe_long, hi_long = failsafe, lrc_first + dpos + GATE_LATE_S + extra
        if D <= GATE_D_SIGNIFICANT_S and mv:
            # MV-titled without a duration gap: hold at most GATE_MV_SMALLGAP_HOLD_S past line 1 (a +20 s window
            # hid MV lyrics ~20 s on real captures) -- unless the separated vocals are silent at line 1 (an
            # intro the LRC does not have), then the long window applies (see _intro_tick)
            extra = 0.0
            failsafe = lrc_first + GATE_MV_SMALLGAP_HOLD_S
        if D <= GATE_D_SIGNIFICANT_S and not mv:
            # normal upload / album (no long intro expected): never hold the lyrics long past the first line
            # (pack: 1.0 s; core gate: 3 s, it often cannot hear a singer entering a dense mix)
            failsafe = lrc_first + (GATE_NOPACK_HOLD_S if self._sep_reason() is not None else GATE_NORMAL_HOLD_S)
        self._intro = {"lrc_first": lrc_first, "D": D, "mv": mv, "lo": lrc_first - GATE_EARLY_S,
                       "hi": lrc_first + dpos + GATE_LATE_S + extra,
                       "failsafe": failsafe, "failsafe_long": failsafe_long, "hi_long": hi_long,
                       "mv_short": bool(mv and D <= GATE_D_SIGNIFICANT_S),
                       "l1_unreliable": False,
                       "state": "waiting", "last_fed": None, "coarse_kicked": False}
        starts = np.asarray(info["starts_ms"][:10], dtype=float) / 1000.0
        iv = np.diff(starts)
        untrusted = bool(iv.size >= 4 and iv.min() > 0 and (iv.max() - iv.min()) <= 0.05 * iv.mean())
        if untrusted:
            self._intro["lrc_untrusted"] = True  # evenly spaced timestamps: generated, not real timing
        if (mv and lrc_first < GATE_L1_UNRELIABLE_S or untrusted) and self._sep_reason() is None:
            # an MV whose LRC puts line 1 in the first 2 s (e.g. 0.0): that time is not evidence of where the
            # singing starts -> no short hold; anchor line 1 to the first sustained sung phrase in
            # [0, max(D, 0) + 40 s] (phonetic check applies), else the aligner, else the long failsafe
            it = self._intro
            it.update(l1_unreliable=True, intro_mode=True, mv_short=False,
                      hi=lrc_first + dpos + GATE_L1_SEARCH_S,
                      failsafe=max(failsafe_long, lrc_first + dpos + GATE_L1_SEARCH_S + 3.0))
        # with the pack: prior for the aligner (duration gap; MV titles: intros are common and long)
        self._align.set_prior(dpos if (mv or D > 3.0) else 0.0, 4.0 if mv else 8.0)

    def _intro_feed(self) -> None:
        """Push the newest captured audio (by media time) into the vocal-onset gate."""
        ring = self._ring
        if ring is None or self._intro is None or self._intro["state"] != "waiting":
            return
        snap = ring.snapshot(1.0)
        if snap is None:
            return
        x, start_wall = snap
        end_wall = start_wall + x.shape[1] / ring.sr * 1000
        use_from = self._usable_start_ms(start_wall, end_wall)
        if use_from is None:
            return
        if use_from > start_wall:
            cut = int((use_from - start_wall) / 1000 * ring.sr)
            x, start_wall = x[:, cut:], use_from
        m0 = self.media_time_s(start_wall)
        if m0 is None or x.shape[1] == 0:
            return
        onset = self._vgate.push(x, ring.sr, m0)
        it = self._intro
        if onset is not None and not (it["lo"] <= onset <= it["hi"]):
            self._vgate.reject()  # outside the plausible window (e.g. intro skit): next phrase start only

    def _intro_tick(self, media_now: float | None) -> bool:
        """A9 release rules. Returns True while the gate decides the published state."""
        it = self._intro
        if it is None or self._tid is None:
            return False
        if it["state"] == "released":
            if (it.get("d_release_t") is not None and media_now is not None and self._onset_reason == "duration_gap"
                    and media_now <= it["d_release_t"] + GATE_D_FOLLOW_S):
                # released on D alone: if the first sustained sung phrase turns up a little later, move later
                t_v = self._venv.onset_s
                if t_v is not None and t_v >= it["lrc_first"] + it["D"] - GATE_D_AGREE_S:
                    later = int(round((t_v + GATE_RELEASE_LAG_S - it["lrc_first"]) * 1000))
                    if later > self._onset_offset_ms:
                        self._onset_offset_ms = later
            if self._onset_offset_ms is not None and self._align.offset_now(media_now or 0.0) is None:
                self._publish(PROVISIONAL, self._onset_offset_ms, 0.5, 0, reason=self._onset_reason)
                return True
            return False
        # (1) an aligner offset exists (engine / cached): normal states
        if media_now is not None and self._align.offset_now(media_now) is not None:
            it["state"] = "released"
            return False
        # (2) sustained vocal onset inside the window (pack: separated-vocal envelope; core: mix features)
        pack = self._align.mode == "on" and self._sep_reason() is None
        det = self._venv if pack else self._vgate
        t_v = det.onset_s
        if t_v is not None and not (it["lo"] <= t_v <= it["hi"]):
            det.reject()
            t_v = None
        phon_anchor = None
        if t_v is not None and pack and self._onset_agrees(t_v) and GATE_PHON_CHECK:
            o = t_v + GATE_RELEASE_LAG_S - it["lrc_first"]
            best = self._align.line1_phon_best(o - GATE_PHON_SEARCH_S, o + GATE_PHON_SEARCH_S)
            if best is not None and best[0] < GATE_PHON_MIN_Z:
                # the first sung text does not match lines 1-2: an intro ad-lib -> keep waiting
                log.info("intro gate: onset at %.2f s fails the line-1 phonetic check (z=%.1f)", t_v, best[0])
                det.reject(rearm_s=GATE_REARM_S)
                t_v = None
            elif best is not None:
                phon_anchor = best[1]  # the words of line 1 are sung here: anchor to them
        if t_v is not None and pack and not self._onset_agrees(t_v):
            # with the pack: an onset that agrees with neither the first LRC line nor the duration-gap prior
            # is likely an intro ad-lib -> keep waiting for the aligner (rule 1) or the next phrase start,
            # still capped by the failsafe (stored-feature eval: lyrics > 0.3 s early 5 -> 1 of 36)
            log.info("intro gate: onset at %.2f s does not match line 1 / duration gap: waiting", t_v)
            det.reject()
            t_v = None
        if t_v is not None:
            off = min(max(t_v + GATE_RELEASE_LAG_S - it["lrc_first"], -GATE_EARLY_S),
                      it["hi"] - it["lrc_first"])
            if phon_anchor is not None:
                off = max(off, phon_anchor + GATE_RELEASE_LAG_S)  # never earlier than the matched words
            self._onset_offset_ms = int(round(off * 1000))
            self._onset_reason = "vocal_onset"
            it["state"] = "released"
            log.info("intro gate: vocals at %.2f s -> provisional %+d ms", t_v, self._onset_offset_ms)
            self._align.set_prior(off, 4.0)
            self._publish(PROVISIONAL, self._onset_offset_ms, 0.5, 0, reason="vocal_onset", force=True)
            return True
        # (2b) a long duration gap (media much longer than the LRC: an intro): release with offset D at
        # line 1 + D + 0.5 s; the aligner corrects it when it has an estimate (rule 1)
        if (media_now is not None and it["D"] > GATE_D_SIGNIFICANT_S
                and media_now >= it["lrc_first"] + it["D"] + GATE_D_RELEASE_PAD_S):
            # late bias like an onset release, and never earlier than a sung phrase already seen near D
            off = it["D"] + GATE_D_LAG_S
            t_v = self._venv.onset_s
            if t_v is not None and t_v >= it["lrc_first"] + it["D"] - GATE_D_AGREE_S:
                off = max(off, t_v + GATE_RELEASE_LAG_S - it["lrc_first"])
            self._onset_offset_ms = int(round(off * 1000))
            self._onset_reason = "duration_gap"
            it["state"] = "released"
            it["d_release_t"] = media_now
            log.info("intro gate: no onset/aligner by line 1 + D: provisional duration gap %+d ms",
                     self._onset_offset_ms)
            self._publish(PROVISIONAL, self._onset_offset_ms, 0.4, 0, reason="duration_gap", force=True)
            return True
        # (3) failsafe: never hold lyrics past lrc_first + max(D, 0) + 8 s
        if (media_now is not None and media_now > it["failsafe"] and it.get("mv_short") and pack
                and not it.get("intro_mode")):
            # MV, no duration gap: is anyone singing at line 1? (separated vocals around line 1)
            frac, cov = self._venv.activity(it["lrc_first"] - 0.5, it["lrc_first"] + GATE_MV_SMALLGAP_HOLD_S)
            if cov < 0.8 and media_now < it["failsafe_long"]:
                self._publish(WAITING_VOCALS, 0, 0.0, 0)  # vocal track around line 1 not analysed yet
                return True
            z = None
            if cov >= 0.8 and frac >= GATE_MV_SILENT_FRAC and GATE_PHON_CHECK:
                # voice at line 1 -- but is it line 1's text? (best match within the hold window)
                best = self._align.line1_phon_best(-0.5, GATE_MV_SMALLGAP_HOLD_S)
                if best is not None:
                    z = best[0]
                    if z >= GATE_PHON_MIN_Z:
                        self._onset_offset_ms = int(round((best[1] + GATE_RELEASE_LAG_S) * 1000))
                        self._onset_reason = "phonetic_line1"
                        it["state"] = "released"
                        self._publish(PROVISIONAL, self._onset_offset_ms, 0.5, 0, reason="phonetic_line1",
                                      force=True)
                        return True
            if cov >= 0.8 and (frac < GATE_MV_SILENT_FRAC or (z is not None and z < GATE_PHON_MIN_Z)):
                # silent vocal track where the LRC says the singing starts: an MV intro the LRC does not
                # have (same duration, album timing) -> wait for the first sung phrase after line 1
                it["intro_mode"] = True
                it["failsafe"], it["hi"] = it["failsafe_long"], it["hi_long"]
                det.reject()
                det.need_break = False
                log.info("intro gate: no voice at line 1 of an MV: waiting for the singer (until %.1f s)",
                         it["failsafe"])
                self._publish(WAITING_VOCALS, 0, 0.0, 0)
                return True
        if media_now is not None and media_now > it["failsafe"]:
            it["state"] = "released"
            res = self._align.result
            best_conf = max((sg.conf for sg in res.segments), default=0.0) if res is not None else 0.0
            if pack and (it.get("l1_unreliable") or it.get("lrc_untrusted") or (it["mv"] and best_conf < 0.3)):
                # Hard rule 0: timing that cannot be verified for this media is not shown -> unsynced
                # display until the aligner locks
                self._unverified = True
                log.info("intro gate: timing unverified by %.1f s -> unsynced display", it["failsafe"])
                self._publish(UNAVAILABLE, 0, 0.0, 0, reason="unverified", force=True)
                return False
            log.info("intro gate: no vocal onset by %.1f s -> album timing", it["failsafe"])
            self._publish(MEASURING, 0, 0.0, 0)  # the loop refines this (unavailable reason without the pack)
            return False
        self._publish(WAITING_VOCALS, 0, 0.0, 0)
        return True

    def _idle(self) -> tuple:
        """Published when nothing trustworthy is known: measuring / 0, or the unverified unsynced display."""
        if self._unverified:
            return (UNAVAILABLE, 0, 0.0, 0, False, "unverified")
        return (MEASURING, 0, 0.0, 0)

    def _onset_agrees(self, t_v: float) -> bool:
        it = self._intro
        dv = t_v - it["lrc_first"]
        if it["D"] > GATE_D_SIGNIFICANT_S:
            return abs(dv - it["D"]) <= GATE_D_AGREE_S
        if it.get("l1_unreliable"):  # line 1 time carries no information: the first sung phrase
            return t_v >= 0.0
        if it.get("intro_mode"):  # MV intro detected (silent vocals at line 1): the first phrase after it
            return dv > GATE_LINE1_LATE_S
        early = GATE_LINE1_EARLY_MV_S if it["mv"] else GATE_LINE1_EARLY_S  # MVs: pickups / ad-libs before line 1
        return -early <= dv <= GATE_LINE1_LATE_S

    def _intro_rearm_after_seek(self, media_now: float | None) -> None:
        """Seek to before the first line with no offset established: wait for the vocals again."""
        it = self._intro
        if (it is None or media_now is None or media_now >= it["lrc_first"] or self._onset_offset_ms is not None
                or self._align.offset_now(media_now) is not None):
            return
        self._vgate.reset()
        it["state"] = "waiting"

    def _sep_reason(self) -> str | None:
        """Reason the separator cannot run (None = it can, or it does not say)."""
        sep = self._sep
        if getattr(sep, "mode", None) == "unavailable" and getattr(sep, "unavailable_reason", None):
            return sep.unavailable_reason
        check = getattr(sep, "availability", None)
        try:
            return check() if check is not None else (
                "error" if getattr(sep, "mode", None) == "unavailable" else None)
        except Exception:
            return "error"

    def _unavailable_reason(self, info: dict | None) -> str | None:
        """Why AutoSync cannot or need not run for this track: disabled (setting off) | no_timing (lyrics
        unsynced / instrumental / not found) | pack_absent | unsupported_gpu | error; None = it will measure."""
        if not self._enabled:
            return "disabled"
        if not info or not info.get("starts_ms"):
            return "no_timing"
        return self._sep_reason()

    def _publish(self, state: str, offset: int, conf: float, n: int, force: bool = False,
                 reason: str | None = None) -> dict | None:
        if self._tid is None:
            return None
        p = {"track_id": self._tid, "offset_ms": int(offset), "confidence": float(conf), "lines": int(n),
             "state": state}
        if state == UNAVAILABLE:  # why auto-sync is not running (UI text)
            p["reason"] = reason if reason in UNAVAILABLE_REASONS else "error"
        elif reason is not None:
            p["reason"] = reason  # e.g. provisional from the A9 vocal-onset gate: "vocal_onset"
        if state == WAITING_VOCALS and self._intro is not None:
            p["gate"] = {"lrc_first_ms": int(round(self._intro["lrc_first"] * 1000)),
                         "window_end_ms": int(round(self._intro["failsafe"] * 1000))}
        last = self._last_emit
        if (not force and last is not None and last["track_id"] == p["track_id"] and last["state"] == state
                and last.get("reason") == p.get("reason")
                and abs(last["offset_ms"] - p["offset_ms"]) < EMIT_MIN_CHANGE_MS):
            return None
        self._last_emit = p
        try:
            self._emit_cb("sync.auto", dict(p))
        except Exception as e:
            log.warning("autosync emit failed: %s", type(e).__name__)
        return p

    def _switch_track(self, info: dict | None) -> None:
        # same media, other lyrics version (audio-driven version switch): captured audio stays valid
        switched = (bool(info) and info.get("track_id") == self._tid
                    and bool(((info or {}).get("hints") or {}).get("switched")))
        self._gen += 1
        self._align.reset(self._gen, info)
        self._align_emitting = False
        self._legacy_now = None
        same_track = (bool(info) and info.get("track_id") == self._tid and self._last_emit is not None
                      and self._last_emit.get("state") == MEASURING and self._enabled)
        self._tid = info.get("track_id") if info else None
        self._key = info.get("key") if info else None
        self._est = OffsetEstimator()
        self._locked_ms = None
        self._stored_ms = None
        self._pending = 0
        self._act = {}
        self._lag_s = None
        self._zero_runs = 0
        hints = (info or {}).get("hints") or {}
        lrc_d, media_d = hints.get("lrc_duration_ms"), (info or {}).get("media_duration_ms")
        dgap = abs(lrc_d - media_d) if lrc_d and media_d else 0
        # Hard rule 0 / A6: timing that cannot be trusted -> wide search from the first run
        self._wide = bool(dgap > WIDE_DURATION_TRIGGER_MS or hints.get("timing_disagree"))
        self._lag_hi_s = max(WIDE_LAG_HI_MIN_S, dgap / 1000 + 5.0)
        if self._wide:
            log.info("autosync: wide search armed (duration gap %d ms, disagree=%s)", dgap,
                     bool(hints.get("timing_disagree")))
        if not same_track:
            self._last_emit = None
        self._last_run = time.monotonic()
        if self._ring is not None and not switched:
            self._ring.reset()  # audio of the previous track is useless
        if self._tid is None:
            return
        cached = info.get("cached") if info else None
        self._align_key = info.get("align_key") if info else None
        self._setup_intro(info)
        if self._enabled and self._align.mode == "on" and self._align.cached is not None:
            # A8: replay of a known track/version: show the cached alignment at once (provisional), the
            # live engine verifies it (and replaces or drops it)
            now = self.media_time_s(self._now()) or 0.0
            off_c = self._align.cached_offset(now)
            if off_c is not None:
                self._align_emitting = True
                self._publish(PROVISIONAL, off_c, float(self._align.cached.get("confidence", 0.5)), 0, force=True)
                return
        why = self._unavailable_reason(info)
        if why is not None:
            self._publish(UNAVAILABLE, 0, 0.0, 0, force=True, reason=why)
        elif cached and isinstance(cached.get("deltas"), dict) and self._align.mode != "on":
            off_c = int(cached.get("offset_ms", 0))
            if abs(off_c) > CLAMP_MS:  # a wide-search result: keep matching around it
                self._est.clamp_ms, self._lag_s = WIDE_CLAMP_MS, off_c / 1000.0
            self._est.seed({int(k): float(v) for k, v in cached["deltas"].items()})
            self._locked_ms = self._stored_ms = off_c
            self._publish(LOCKED, int(cached.get("offset_ms", 0)), float(cached.get("confidence", 0.5)),
                          int(cached.get("lines", 0)), force=True)
        elif self._intro is not None:  # A9: the gate owns the state from the first moment (no lyric flash)
            self._publish(WAITING_VOCALS, 0, 0.0, 0, force=True)
        elif not same_track:  # lyrics just arrived for the same track: state already announced
            self._publish(MEASURING, 0, 0.0, 0, force=True)

    # ------------------------------------------------------------------ thread

    def _run(self, stop: threading.Event) -> None:
        from .audio import _ComApartment
        with _ComApartment():
            try:
                self._loop(stop)
            except Exception as e:
                log.error("autosync stopped: %s", type(e).__name__)
                log.debug("autosync failure detail", exc_info=True)

    def _loop(self, stop: threading.Event) -> None:
        stream = pa_inst = None
        idle_since = None
        cur_key = None
        was_enabled = self._enabled
        try:
            while not stop.is_set():
                info = None
                try:
                    info = self._get()
                except Exception:
                    info = None
                k = (info or {}).get("track_id"), (info or {}).get("key")
                if k != cur_key or self._enabled != was_enabled:
                    cur_key, was_enabled = k, self._enabled
                    self._switch_track(info)
                latest = self._clock[-1] if self._clock else None
                playing = bool(latest and latest.get("track_id") == self._tid and latest.get("status") == "playing")
                every = self._cadence()
                why = self._sep_reason() if (self._enabled and info and info.get("starts_ms")) else None
                media_now = self.media_time_s(self._now()) if playing else None
                if self._kick_intro:
                    self._kick_intro = False
                    self._intro_rearm_after_seek(media_now)
                gating = self._intro is not None and self._intro["state"] == "waiting"
                if not (playing and self._intro_tick(media_now)) and why is not None and self._tid is not None:
                    self._publish(UNAVAILABLE, 0, 0.0, 0, reason=why)  # deduplicated
                infer = bool(why is None and self._sep.mode != "unavailable" and every is not None)
                # capture runs for inference (pack) or for the A9 intro gate (core only); never when the user
                # turned auto-sync off (self._enabled False: privacy switch)
                want = bool(self._enabled and self._capture and info and info.get("starts_ms") and playing
                            and self._visible and (infer or gating))
                if want and stream is None:
                    stream, pa_inst = self._open_stream()
                    if stream is None:
                        self._publish(UNAVAILABLE, 0, 0.0, 0, reason="error")
                        stop.wait(5.0)
                        continue
                    self._last_run = time.monotonic()
                if not want and stream is not None:
                    idle_since = idle_since or time.monotonic()
                    if time.monotonic() - idle_since > IDLE_CLOSE_S:
                        self._close_stream(stream, pa_inst)
                        stream = pa_inst = None
                else:
                    idle_since = None
                if self._kick and want:  # seek / resume: next run as soon as a minimal window exists
                    self._kick = False
                    self._last_run = min(self._last_run, time.monotonic() - every + MIN_WINDOW_S)
                if want and stream is not None and gating:
                    try:
                        self._intro_feed()
                    except Exception as e:
                        log.debug("intro gate feed failed: %s", type(e).__name__)
                it = self._intro
                if (infer and it is not None and self._vgate.onset_s is not None and not it["coarse_kicked"]
                        and media_now is not None and media_now >= self._vgate.onset_s + GATE_COARSE_AFTER_S):
                    it["coarse_kicked"] = True  # first coarse alignment soon after the vocals start
                    self._last_run = min(self._last_run, time.monotonic() - (every or 0.0))
                if infer and want and stream is not None and time.monotonic() - self._last_run >= every:
                    self._last_run = time.monotonic()
                    self._cycle(info, every)
                if self._align.mode == "on" and playing and self._align.result is not None:
                    try:
                        self._align_publish(self.media_time_s(self._now()))
                    except Exception as e:
                        log.debug("align tick failed: %s", type(e).__name__)
                idle = getattr(self._sep, "idle_check", None)
                if idle is not None:
                    idle()  # the separation worker exits after ~2 min without work
                stop.wait(POLL_S)
        finally:
            if stream is not None:
                self._close_stream(stream, pa_inst)
            halt = getattr(self._sep, "stop", None)
            if halt is not None:
                halt()

    def _cycle(self, info: dict, every: float = RUN_EVERY_S) -> None:
        ring = self._ring
        # features accumulate per track, so a run only needs the new audio plus some context
        win = min(WINDOW_S, max(MIN_WINDOW_S, every + 4.0))
        snap = ring.snapshot(win) if ring is not None else None
        if snap is None:
            return
        x, start_wall = snap
        end_wall = start_wall + x.shape[1] / ring.sr * 1000
        use_from = self._usable_start_ms(start_wall, end_wall)
        if use_from is None:
            return
        if use_from > start_wall:
            cut = int((use_from - start_wall) / 1000 * ring.sr)
            x, start_wall = x[:, cut:], use_from
        if x.shape[1] < MIN_WINDOW_S * ring.sr:
            return
        media_start = self.media_time_s(start_wall)
        if media_start is None:
            return
        self.process_window(x, ring.sr, media_start, list(info["starts_ms"]), info.get("ends_ms"))

    def _open_stream(self):
        try:
            import pyaudiowpatch as pa
            p = pa.PyAudio()
            try:
                wasapi = p.get_host_api_info_by_type(pa.paWASAPI)
                spk = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
                lb = next((d for d in p.get_loopback_device_info_generator() if spk["name"] in d["name"]), None)
                if lb is None:
                    raise OSError("no loopback")
                ch, sr = max(1, int(lb["maxInputChannels"])), int(lb["defaultSampleRate"])
                self._ring = _Ring(sr, ch)
                ring = self._ring

                def cb(in_data, frame_count, time_info, status):
                    ring.write(in_data, time.time() * 1000, bool(status & getattr(pa, "paInputOverflow", 2)))
                    return (None, pa.paContinue)

                s = p.open(format=pa.paFloat32, channels=ch, rate=sr, input=True, input_device_index=lb["index"],
                           frames_per_buffer=1024, stream_callback=cb)
                s.start_stream()
                log.info("autosync capture started (%d Hz, %d ch)", sr, ch)
                return s, p
            except Exception:
                p.terminate()
                raise
        except Exception as e:
            log.warning("autosync capture unavailable: %s", type(e).__name__)
            return None, None

    @staticmethod
    def _close_stream(stream, p) -> None:
        for fn in (getattr(stream, "stop_stream", None), getattr(stream, "close", None),
                   getattr(p, "terminate", None)):
            try:
                if fn:
                    fn()
            except Exception:
                pass
