"""Beat pulse from the speakers (PROTOCOL v1.1 §C/§D): WASAPI loopback -> `audio.pulse` events at ~30 Hz.

Privacy: audio is analysed in memory only; nothing is stored, logged or sent anywhere.

* `PulseAnalyzer` is pure (no devices, injected time) and unit-tested with synthetic signals.
* `AudioPulse` owns a daemon thread: opens the default output's loopback with PyAudioWPatch in *callback*
  mode (loopback delivers no buffers while the system is silent, so the analysis tick never blocks on a
  read; silence simply decays to level 0), re-opens when the default output device changes (checked
  every 2 s through the Windows MMDevice API) or the stream dies, and emits one `app.error`
  AUDIO_UNAVAILABLE then stops quietly if capture is impossible.
"""

from __future__ import annotations

import collections
import logging
import math
import threading
import time
from typing import Callable

import numpy as np

log = logging.getLogger("atlasmusic.backend.audio")

TICK_HZ = 30.0
FFT_SIZE = 2048
BASS_LO_HZ = 40.0
BASS_HI_HZ = 150.0
NORM_WINDOW_S = 10.0
FLUX_WINDOW_S = 1.5
REFRACTORY_S = 0.15
THRESH_K = 1.5
MIN_REL_FLUX = 0.35  # bass magnitude must rise >= 35 % frame-over-frame to count as an onset
LEVEL_FLOOR = 0.02  # RMS (full scale 1.0) below which auto-gain does not amplify: silence stays ~0
BASS_FLOOR = 0.5  # bass band magnitude floor for the same purpose (Hann-windowed rfft units)
DEVICE_CHECK_S = 2.0
STOP_JOIN_S = 1.0
MAX_BUFFERED_CHUNKS = 64


class _RollingMax:
    """Max over a time window, decimated into 0.5 s buckets (cheap, bounded)."""

    def __init__(self, window_s: float, bucket_s: float = 0.5):
        self._n = max(1, int(round(window_s / bucket_s)))
        self._bucket_s = bucket_s
        self._buckets: collections.deque = collections.deque(maxlen=self._n)
        self._cur = 0.0
        self._cur_start: float | None = None

    def push(self, v: float, t: float) -> float:
        if self._cur_start is None:
            self._cur_start = t
        if t - self._cur_start >= self._bucket_s:
            self._buckets.append(self._cur)
            self._cur, self._cur_start = 0.0, t
        self._cur = max(self._cur, v)
        return max(self._cur, max(self._buckets, default=0.0))


class PulseAnalyzer:
    def __init__(self, sample_rate: int):
        self.sr = int(sample_rate)
        self._win = np.hanning(FFT_SIZE).astype(np.float32)
        freqs = np.fft.rfftfreq(FFT_SIZE, 1.0 / self.sr)
        self._bass_bins = np.where((freqs >= BASS_LO_HZ) & (freqs <= BASS_HI_HZ))[0]
        if self._bass_bins.size == 0:  # absurd sample rate: nearest bin
            self._bass_bins = np.array([int(np.argmin(np.abs(freqs - 80.0)))])
        self._ring = np.zeros(FFT_SIZE, dtype=np.float32)
        self._prev_mag: np.ndarray | None = None
        self._level = 0.0
        self._bass = 0.0
        self._lvl_max = _RollingMax(NORM_WINDOW_S)
        self._bass_max = _RollingMax(NORM_WINDOW_S)
        self._flux_hist: collections.deque = collections.deque(maxlen=max(4, int(FLUX_WINDOW_S * TICK_HZ)))
        self._flux_max = _RollingMax(NORM_WINDOW_S)
        self._last_beat_t = -1e9

    @staticmethod
    def _smooth(cur: float, target: float, attack: float = 0.6, release: float = 0.12) -> float:
        a = attack if target > cur else release
        return cur + (target - cur) * a

    def tick(self, mono: np.ndarray | None, t: float) -> dict:
        """Analyse the samples captured since the previous tick (may be empty = silence) at time t (s).
        Returns {"level","bass","beat","strength"} with values in 0..1."""
        if mono is None or mono.size == 0:
            mono = np.zeros(0, dtype=np.float32)
        else:
            mono = np.nan_to_num(np.asarray(mono, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
            mono = np.clip(mono, -4.0, 4.0)
        n = mono.size
        if n >= FFT_SIZE:
            self._ring[:] = mono[-FFT_SIZE:]
        elif n:
            self._ring = np.roll(self._ring, -n)
            self._ring[-n:] = mono
        else:  # silence: no buffers delivered -> the signal is zero
            self._ring = np.roll(self._ring, -(FFT_SIZE // 2))
            self._ring[-(FFT_SIZE // 2):] = 0.0

        rms = float(np.sqrt(np.mean(np.square(mono)))) if n else 0.0
        mag = np.abs(np.fft.rfft(self._ring * self._win))[self._bass_bins]
        bass_raw = float(np.sqrt(np.mean(np.square(mag))))

        # loudness + bass, fast attack / slow release, auto-gain over ~10 s (floored so noise stays ~0)
        self._level = self._smooth(self._level, rms)
        self._bass = self._smooth(self._bass, bass_raw)
        lvl_ref = max(self._lvl_max.push(self._level, t), LEVEL_FLOOR)
        bass_ref = max(self._bass_max.push(self._bass, t), BASS_FLOOR)
        level = min(1.0, self._level / lvl_ref)
        bass = min(1.0, self._bass / bass_ref)

        # onset: positive spectral flux in the bass band vs adaptive threshold
        beat, strength = False, 0.0
        if self._prev_mag is not None:
            diff = mag - self._prev_mag
            flux = float(np.sum(diff[diff > 0]))
            prev_sum = float(np.sum(self._prev_mag))
            rel = flux / (prev_sum + 1e-9)
            hist = self._flux_hist
            mean = float(np.mean(hist)) if hist else 0.0
            std = float(np.std(hist)) if hist else 0.0
            flux_ref = max(self._flux_max.push(flux, t), BASS_FLOOR)
            if (len(hist) >= 3 and flux > mean + THRESH_K * std and rel >= MIN_REL_FLUX
                    and bass_raw >= BASS_FLOOR and t - self._last_beat_t >= REFRACTORY_S):
                beat = True
                self._last_beat_t = t
                strength = max(0.05, min(1.0, flux / flux_ref))
            hist.append(flux)
        self._prev_mag = mag
        return {"level": round(_clamp01(level), 3), "bass": round(_clamp01(bass), 3),
                "beat": beat, "strength": round(_clamp01(strength), 3)}


def _clamp01(v: float) -> float:
    if not math.isfinite(v):
        return 0.0
    return 0.0 if v < 0 else 1.0 if v > 1 else v


# ---------------------------------------------------------------- default render endpoint (ctypes COM)

def default_render_endpoint_id() -> str | None:
    """Windows default render device id (IMMDeviceEnumerator::GetDefaultAudioEndpoint), or None."""
    try:
        import ctypes
        import uuid
        from ctypes import POINTER, WINFUNCTYPE, byref, c_int, c_long, c_void_p, c_wchar_p

        ole32 = ctypes.windll.ole32  # COM must already be initialised on this thread (see _ComApartment)

        def guid(s):
            return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(s).bytes_le)

        clsid = guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
        iid = guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
        enum = c_void_p()
        if ole32.CoCreateInstance(byref(clsid), None, 0x17, byref(iid), byref(enum)) != 0 or not enum:
            return None

        def method(obj, index, *argtypes):
            vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
            return WINFUNCTYPE(c_long, c_void_p, *argtypes)(vtbl[index])

        dev = c_void_p()
        try:
            if method(enum, 4, c_int, c_int, POINTER(c_void_p))(enum, 0, 0, byref(dev)) != 0 or not dev:
                return None  # eRender, eConsole
            try:
                pid = c_wchar_p()
                if method(dev, 5, POINTER(c_wchar_p))(dev, byref(pid)) != 0:
                    return None
                val = pid.value
                ole32.CoTaskMemFree(pid)
                return val
            finally:
                method(dev, 2)(dev)
        finally:
            method(enum, 2)(enum)
    except Exception:
        return None


# ---------------------------------------------------------------- capture thread

class _ComApartment:
    """CoInitializeEx once for the capture thread, balanced by CoUninitialize on exit (SEC-18)."""

    def __enter__(self):
        self._ok = False
        try:
            import ctypes

            hr = ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
            self._ok = hr in (0, 1)  # S_OK / S_FALSE need a matching CoUninitialize; RPC_E_CHANGED_MODE does not
        except Exception:
            self._ok = False
        return self

    def __exit__(self, *exc):
        if self._ok:
            try:
                import ctypes

                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass
        return False


class AudioUnavailable(Exception):
    pass


class AudioPulse:
    def __init__(self, emit: Callable[[str, dict | None], None]):
        self._emit_cb = emit
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seq = 0
        self._error_sent = False
        self._buf: collections.deque = collections.deque(maxlen=MAX_BUFFERED_CHUNKS)

    def start(self) -> None:
        try:
            with self._lock:
                if self._thread is not None and self._thread.is_alive():
                    return
                self._stop = threading.Event()
                self._error_sent = False  # AUDIO_UNAVAILABLE at most once per start()
                self._thread = threading.Thread(target=self._run, args=(self._stop,), name="atlasmusic-audio",
                                                daemon=True)
                self._thread.start()
        except Exception as e:
            log.warning("audio start failed: %s", type(e).__name__)

    def stop(self) -> None:
        try:
            with self._lock:
                t, self._thread = self._thread, None
                self._stop.set()
            if t is not None and t is not threading.current_thread():
                t.join(STOP_JOIN_S)
                if t.is_alive():
                    log.warning("audio thread still closing after %.1f s", STOP_JOIN_S)
        except Exception as e:
            log.warning("audio stop failed: %s", type(e).__name__)

    # ------------------------------------------------------------------

    def _emit(self, name: str, payload: dict | None, stop: threading.Event) -> None:
        if stop.is_set():
            return
        try:
            self._emit_cb(name, payload)
        except Exception as e:
            log.warning("audio emit failed: %s", type(e).__name__)

    def _run(self, stop: threading.Event) -> None:
        with _ComApartment():
            self._run_inner(stop)

    def _run_inner(self, stop: threading.Event) -> None:
        try:
            import pyaudiowpatch as pa
        except Exception:
            self._unavailable(stop, "Audio capture library missing")
            return
        failures = 0
        while not stop.is_set():
            try:
                self._capture_session(pa, stop)
                failures = 0  # clean return = device change / stream ended: reopen
            except AudioUnavailable as e:
                self._unavailable(stop, str(e))
                return
            except Exception as e:
                failures += 1
                log.info("audio capture error (%d): %s", failures, type(e).__name__)
                if failures >= 3:
                    self._unavailable(stop, "Could not capture speaker audio")
                    return
                stop.wait(0.5)

    def _unavailable(self, stop: threading.Event, message: str) -> None:
        if not self._error_sent:
            self._error_sent = True
            self._emit("app.error", {"code": "AUDIO_UNAVAILABLE", "message": message, "recoverable": True}, stop)

    def _capture_session(self, pa, stop: threading.Event) -> None:
        p = pa.PyAudio()  # re-created per session: PortAudio only re-enumerates devices on init
        stream = None
        try:
            try:
                wasapi = p.get_host_api_info_by_type(pa.paWASAPI)
                spk = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
                lb = next((d for d in p.get_loopback_device_info_generator() if spk["name"] in d["name"]), None)
            except Exception:
                raise AudioUnavailable("No audio output device") from None
            if lb is None:
                raise AudioUnavailable("No loopback device for the speakers")
            channels = max(1, int(lb["maxInputChannels"]))
            rate = int(lb["defaultSampleRate"])
            self._buf.clear()

            def callback(in_data, frame_count, time_info, status):
                self._buf.append(in_data)  # bounded deque: old chunks drop, never a backlog
                return (None, pa.paContinue)

            stream = p.open(format=pa.paFloat32, channels=channels, rate=rate, input=True,
                            input_device_index=lb["index"], frames_per_buffer=1024, stream_callback=callback)
            stream.start_stream()
            if self._error_sent:  # recovered (e.g. after a device switch): clear the banner
                self._error_sent = False
                self._emit("app.error", None, stop)
            endpoint = default_render_endpoint_id()
            log.info("audio capture started (%d Hz, %d ch)", rate, channels)
            an = PulseAnalyzer(rate)
            period = 1.0 / TICK_HZ
            next_t = time.monotonic()
            next_check = next_t + DEVICE_CHECK_S
            while not stop.is_set():
                now = time.monotonic()
                chunks = []
                while self._buf:
                    try:
                        chunks.append(self._buf.popleft())
                    except IndexError:
                        break
                mono = None
                if chunks:
                    data = np.frombuffer(b"".join(chunks), dtype=np.float32)
                    usable = (data.size // channels) * channels
                    mono = data[:usable].reshape(-1, channels).mean(axis=1) if usable else None
                res = an.tick(mono, now)
                self._seq += 1
                res["seq"] = self._seq
                self._emit("audio.pulse", res, stop)
                if now >= next_check:
                    next_check = now + DEVICE_CHECK_S
                    if not stream.is_active():
                        log.info("audio stream inactive; reopening")
                        return
                    cur = default_render_endpoint_id()
                    if cur is not None and endpoint is not None and cur != endpoint:
                        log.info("default output device changed; reopening")
                        return
                next_t += period
                delay = next_t - time.monotonic()
                if delay < -0.5:  # fell far behind (sleep/suspend): resync, never burst
                    next_t, delay = time.monotonic(), 0.0
                stop.wait(max(0.0, delay))
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            try:
                p.terminate()
            except Exception:
                pass
