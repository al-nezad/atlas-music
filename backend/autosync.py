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

log = logging.getLogger("starlyrics.backend.autosync")

RING_S = 25.0
WINDOW_S = 20.0
RUN_EVERY_S = 8.0
MIN_WINDOW_S = 10.0
MATCH_LO_S = -1.0
MATCH_HI_S = 1.5
MIN_DELTAS = 4
MAX_MAD_S = 0.35
MIN_MATCHED_FRAC = 0.5
CLAMP_MS = 1500
EMIT_MIN_CHANGE_MS = 40
FPS = 100  # envelope frames per second
FALLBACK_CONFIDENCE = 0.5
GAP_RESET_S = 0.25  # a capture gap (silence / device hiccup) longer than this restarts the ring
POLL_S = 0.25
IDLE_CLOSE_S = 3.0

MEASURING, LOCKED, UNAVAILABLE = "measuring", "locked", "unavailable"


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


def detect_onsets(db: np.ndarray, fps: int = FPS, *, on_frac: float = 0.5, off_frac: float = 0.3,
                  min_range_db: float = 6.0, min_gap_s: float = 0.25, min_len_s: float = 0.12,
                  hang_s: float = 0.15) -> np.ndarray:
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

    def __init__(self, method_factor: float = 1.0):
        self.deltas: dict[int, float] = {}
        self.eligible: set[int] = set()
        self.method_factor = method_factor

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
        offset = int(max(-CLAMP_MS, min(CLAMP_MS, round(med * 1000))))
        conf = self.method_factor * min(1.0, n / 8.0) * max(0.0, 1.0 - mad / MAX_MAD_S) * min(1.0, frac)
        locked = n >= MIN_DELTAS and mad <= MAX_MAD_S and frac >= MIN_MATCHED_FRAC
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


def analyze(x: np.ndarray, sr: int, media_start_s: float, starts_s: list[float],
            separator: VocalEnvelope) -> tuple[set[int], dict[int, float], str]:
    """One analysis window. Returns (eligible line indexes, matches, mode)."""
    dur = x.shape[-1] / sr
    env, mode = separator.envelope(x, sr)
    if mode == "unavailable" or env.size == 0:
        return set(), {}, mode
    onsets = detect_onsets(env) + media_start_s
    lo, hi = media_start_s - MATCH_LO_S, media_start_s + dur - MATCH_HI_S  # whole search range inside window
    eligible = {i for i, s in enumerate(starts_s) if lo <= s <= hi}
    sub = np.array([starts_s[i] if i in eligible else np.nan for i in range(len(starts_s))])
    return eligible, match_lines(sub, onsets), mode


# ====================================================================== capture ring

class _Ring:
    """Rolling float32 buffer with wall-clock timing of every callback (in memory only)."""

    def __init__(self, sr: int, channels: int, seconds: float = RING_S):
        self.sr, self.ch = sr, channels
        self.size = int(sr * seconds)
        self.buf = np.zeros((self.size, channels), dtype=np.float32)
        self.total = 0  # frames written since reset
        self.marks: collections.deque = collections.deque(maxlen=200)  # (frames_total, wall_ms)
        self.lock = threading.Lock()

    def reset(self) -> None:
        with self.lock:
            self.total = 0
            self.marks.clear()

    def write(self, data: bytes, wall_ms: float) -> None:
        a = np.frombuffer(data, dtype=np.float32)
        n = a.size // self.ch
        if n <= 0:
            return
        a = a[: n * self.ch].reshape(n, self.ch)
        with self.lock:
            if self.marks:
                last_frames, last_wall = self.marks[-1]
                expected = last_wall + n / self.sr * 1000
                if wall_ms - expected > GAP_RESET_S * 1000:  # silence gap: timeline broken, restart
                    self.total = 0
                    self.marks.clear()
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
                 capture: bool = True, now_ms: Callable[[], float] = lambda: time.time() * 1000):
        """get_track_lines() -> None or {"track_id", "starts_ms": [int] | None, "key": str | None,
        "cached": {"offset_ms","confidence","lines","deltas"} | None}. store(key, record) persists a lock."""
        self._emit_cb = emit
        self._get = get_track_lines
        self._store = store
        self._sep = separator or VocalEnvelope()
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

    # ------------------------------------------------------------------ public hooks (thread-safe)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), name="starlyrics-autosync",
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

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def on_clock(self, payload: dict | None) -> None:
        if payload:
            self._clock.append(dict(payload))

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

    def process_window(self, x: np.ndarray, sr: int, media_start_s: float, starts_ms: list[int]) -> dict | None:
        starts_s = [s / 1000.0 for s in starts_ms]
        t0 = time.perf_counter()
        eligible, matches, mode = analyze(x, sr, media_start_s, starts_s, self._sep)
        if mode == "unavailable":
            return self._publish(UNAVAILABLE, 0, 0.0, 0)
        self._est.method_factor = 1.0 if mode == "cuda" else FALLBACK_CONFIDENCE
        if len(eligible) >= 2:
            self._est.add(eligible, matches)
        state, off, conf, n = self._est.estimate()
        self.runs.append({"mode": mode, "sep_ms": round(self._sep.last_ms), "total_ms":
                          round((time.perf_counter() - t0) * 1000), "eligible": len(eligible),
                          "matched": len(matches), "state": state, "offset_ms": off, "mad_gpu_mib":
                          round(self._sep.peak_mib)})
        log.info("autosync run: %s sep=%d ms eligible=%d matched=%d -> %s %+d ms conf=%.2f n=%d",
                 mode, self._sep.last_ms, len(eligible), len(matches), state, off, conf, n)
        out = self._publish(state, off, conf, n)
        if state == LOCKED and self._store and self._key:
            try:
                self._store(self._key, {"offset_ms": off, "confidence": conf, "lines": n,
                                        "deltas": {str(k): round(v, 4) for k, v in self._est.deltas.items()}})
            except Exception as e:
                log.warning("autosync store failed: %s", type(e).__name__)
        return out

    def _publish(self, state: str, offset: int, conf: float, n: int, force: bool = False) -> dict | None:
        if self._tid is None:
            return None
        p = {"track_id": self._tid, "offset_ms": int(offset), "confidence": float(conf), "lines": int(n),
             "state": state}
        last = self._last_emit
        if (not force and last is not None and last["track_id"] == p["track_id"] and last["state"] == state
                and abs(last["offset_ms"] - p["offset_ms"]) < EMIT_MIN_CHANGE_MS):
            return None
        self._last_emit = p
        try:
            self._emit_cb("sync.auto", dict(p))
        except Exception as e:
            log.warning("autosync emit failed: %s", type(e).__name__)
        return p

    def _switch_track(self, info: dict | None) -> None:
        same_track = (bool(info) and info.get("track_id") == self._tid and self._last_emit is not None
                      and self._last_emit.get("state") == MEASURING and self._enabled)
        self._tid = info.get("track_id") if info else None
        self._key = info.get("key") if info else None
        self._est = OffsetEstimator()
        if not same_track:
            self._last_emit = None
        self._last_run = time.monotonic()
        if self._ring is not None:
            self._ring.reset()  # audio of the previous track is useless
        if self._tid is None:
            return
        cached = info.get("cached") if info else None
        if not self._enabled:
            self._publish(UNAVAILABLE, 0, 0.0, 0, force=True)
        elif cached and isinstance(cached.get("deltas"), dict):
            self._est.seed({int(k): float(v) for k, v in cached["deltas"].items()})
            self._publish(LOCKED, int(cached.get("offset_ms", 0)), float(cached.get("confidence", 0.5)),
                          int(cached.get("lines", 0)), force=True)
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
                want = bool(self._enabled and self._capture and info and info.get("starts_ms") and playing
                            and self._sep.mode != "unavailable")
                if want and stream is None:
                    stream, pa_inst = self._open_stream()
                    if stream is None:
                        self._publish(UNAVAILABLE, 0, 0.0, 0)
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
                if want and stream is not None and time.monotonic() - self._last_run >= RUN_EVERY_S:
                    self._last_run = time.monotonic()
                    self._cycle(info)
                stop.wait(POLL_S)
        finally:
            if stream is not None:
                self._close_stream(stream, pa_inst)

    def _cycle(self, info: dict) -> None:
        ring = self._ring
        snap = ring.snapshot(WINDOW_S) if ring is not None else None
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
        self.process_window(x, ring.sr, media_start, list(info["starts_ms"]))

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
                    ring.write(in_data, time.time() * 1000)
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
