import threading
import time
import unittest
from unittest import mock

import numpy as np

from backend import audio
from backend.audio import TICK_HZ, AudioPulse, PulseAnalyzer

SR = 48000
HOP = int(SR / TICK_HZ)


def run(signal: np.ndarray, sr: int = SR):
    an = PulseAnalyzer(sr)
    out = []
    for i in range(0, len(signal) - HOP + 1, HOP):
        out.append((i / sr, an.tick(signal[i:i + HOP], i / sr)))
    return out


def kick_train(bpm=120.0, seconds=10.0, sr=SR, amp=0.8):
    t = np.arange(int(seconds * sr)) / sr
    sig = np.zeros_like(t, dtype=np.float32)
    period = 60.0 / bpm
    for start in np.arange(0.25, seconds, period):
        idx = (t >= start) & (t < start + 0.3)
        tt = t[idx] - start
        sig[idx] += (amp * np.exp(-tt / 0.06) * np.sin(2 * np.pi * (60 + 40 * np.exp(-tt / 0.02)) * tt)).astype(np.float32)
    rng = np.random.default_rng(1)
    sig += (0.01 * rng.standard_normal(sig.size)).astype(np.float32)  # a little hiss
    return sig


class AnalyzerTests(unittest.TestCase):
    def test_kick_train_120_bpm(self):
        res = run(kick_train())
        beat_times = [t for t, r in res if r["beat"]]
        rate = len(beat_times) / 10.0
        self.assertGreaterEqual(rate, 1.7)
        self.assertLessEqual(rate, 2.2)
        gaps = np.diff(beat_times)
        self.assertTrue(np.all(gaps >= audio.REFRACTORY_S))
        self.assertTrue(all(0 < r["strength"] <= 1 for t, r in res if r["beat"]))

    def test_refractory_with_dense_onsets(self):
        res = run(kick_train(bpm=900, seconds=4))  # onsets every 67 ms
        beat_times = [t for t, r in res if r["beat"]]
        self.assertTrue(np.all(np.diff(beat_times) >= audio.REFRACTORY_S - 1e-9))

    def test_silence(self):
        an = PulseAnalyzer(SR)
        for i in range(300):
            r = an.tick(np.zeros(HOP, np.float32) if i % 2 else None, i / TICK_HZ)  # zeros or no buffers
            self.assertFalse(r["beat"])
            self.assertLess(r["level"], 0.01)
            self.assertLess(r["bass"], 0.01)

    def test_silence_after_music_decays(self):
        an = PulseAnalyzer(SR)
        sig = kick_train(seconds=3)
        for i in range(0, len(sig) - HOP, HOP):
            an.tick(sig[i:i + HOP], i / SR)
        r = None
        for k in range(60):
            r = an.tick(None, 3 + k / TICK_HZ)
        self.assertLess(r["level"], 0.05)
        self.assertFalse(r["beat"])

    def test_constant_tone_no_repeated_beats(self):
        t = np.arange(10 * SR) / SR
        tone = (0.9 * np.sin(2 * np.pi * 80 * t)).astype(np.float32)
        res = run(tone)
        beats = [x for x, r in res if r["beat"]]
        self.assertLessEqual(len(beats), 1)  # at most the initial onset
        self.assertTrue(all(x < 0.5 for x in beats))

    def test_bounds_and_types(self):
        rng = np.random.default_rng(2)
        sigs = [kick_train(amp=3.0), (rng.standard_normal(5 * SR) * 5).astype(np.float32),
                np.full(3 * SR, np.nan, np.float32), (1e-6 * rng.standard_normal(3 * SR)).astype(np.float32)]
        for s in sigs:
            for _, r in run(s):
                self.assertEqual(set(r), {"level", "bass", "beat", "strength"})
                for k in ("level", "bass", "strength"):
                    self.assertGreaterEqual(r[k], 0.0)
                    self.assertLessEqual(r[k], 1.0)
                self.assertIsInstance(r["beat"], bool)

    def test_auto_gain_quiet_music_still_reaches_high_level(self):
        res = run(kick_train(amp=0.1))
        self.assertGreater(max(r["level"] for _, r in res), 0.8)
        self.assertGreater(sum(r["beat"] for _, r in res), 10)


class AudioPulseTests(unittest.TestCase):
    def test_unavailable_emits_one_error_and_stops(self):
        events = []
        ap = AudioPulse(lambda n, p: events.append((n, p)))

        class BrokenPa:
            paWASAPI = 13

            class PyAudio:
                def get_host_api_info_by_type(self, t):
                    raise OSError("no wasapi")

                def terminate(self):
                    pass

        with mock.patch.dict("sys.modules", {"pyaudiowpatch": BrokenPa}):
            ap.start()
            deadline = time.monotonic() + 2
            while not events and time.monotonic() < deadline:
                time.sleep(0.01)
            ap.stop()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "app.error")
        self.assertEqual(events[0][1]["code"], "AUDIO_UNAVAILABLE")
        self.assertTrue(events[0][1]["recoverable"])

    def test_reopens_when_default_device_changes(self):
        opened = []
        events = []

        class Stream:
            def start_stream(self):
                pass

            def is_active(self):
                return True

            def stop_stream(self):
                pass

            def close(self):
                pass

        class FakePa:
            paWASAPI, paFloat32, paContinue = 13, 1, 0

            class PyAudio:
                def __init__(self):
                    opened.append(time.monotonic())

                def get_host_api_info_by_type(self, t):
                    return {"defaultOutputDevice": 0}

                def get_device_info_by_index(self, i):
                    return {"name": "Speakers"}

                def get_loopback_device_info_generator(self):
                    yield {"name": "Speakers [Loopback]", "index": 5, "maxInputChannels": 2, "defaultSampleRate": SR}

                def open(self, **kw):
                    return Stream()

                def terminate(self):
                    pass

        ids = iter(["dev-1", "dev-1", "dev-2"] + ["dev-2"] * 1000)
        with mock.patch.dict("sys.modules", {"pyaudiowpatch": FakePa}),                 mock.patch.object(audio, "default_render_endpoint_id", lambda: next(ids)),                 mock.patch.object(audio, "DEVICE_CHECK_S", 0.1):
            ap = AudioPulse(lambda n, p: events.append((n, p)))
            ap.start()
            time.sleep(0.8)
            ap.stop()
        self.assertEqual(len(opened), 2)  # initial open + one reopen after dev-1 -> dev-2
        seqs = [p["seq"] for n, p in events if n == "audio.pulse"]
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertFalse([e for e in events if e[0] == "app.error"])

    def test_start_stop_idempotent_fast_with_fake_device(self):
        events = []
        lock = threading.Lock()

        def emit(n, p):
            with lock:
                events.append((n, p))

        class FakeStream:
            def __init__(self, cb):
                self.cb = cb
                self.active = True

            def start_stream(self):
                def feed():
                    sig = kick_train(seconds=2).tobytes()
                    for i in range(0, len(sig), 4096 * 2):
                        if not self.active:
                            return
                        self.cb(sig[i:i + 4096 * 2], 1024, None, 0)
                        time.sleep(0.02)
                threading.Thread(target=feed, daemon=True).start()

            def is_active(self):
                return self.active

            def stop_stream(self):
                self.active = False

            def close(self):
                self.active = False

        class FakePa:
            paWASAPI = 13
            paFloat32 = 1
            paContinue = 0

            class PyAudio:
                def get_host_api_info_by_type(self, t):
                    return {"defaultOutputDevice": 0}

                def get_device_info_by_index(self, i):
                    return {"name": "Speakers"}

                def get_loopback_device_info_generator(self):
                    yield {"name": "Speakers [Loopback]", "index": 5, "maxInputChannels": 2, "defaultSampleRate": SR}

                def open(self, **kw):
                    return FakeStream(kw["stream_callback"])

                def terminate(self):
                    pass

        with mock.patch.dict("sys.modules", {"pyaudiowpatch": FakePa}), \
                mock.patch.object(audio, "default_render_endpoint_id", return_value="dev-1"):
            ap = AudioPulse(emit)
            ap.start()
            ap.start()
            time.sleep(0.6)
            t0 = time.monotonic()
            ap.stop()
            ap.stop()
            self.assertLess(time.monotonic() - t0, 1.1)
        n = len(events)
        time.sleep(0.15)
        self.assertEqual(len(events), n)  # nothing after stop
        pulses = [p for name, p in events if name == "audio.pulse"]
        self.assertGreater(len(pulses), 8)  # ~30 Hz
        self.assertEqual(set(pulses[0]), {"level", "bass", "beat", "strength", "seq"})
        seqs = [p["seq"] for p in pulses]
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertGreater(max(p["level"] for p in pulses), 0.3)


if __name__ == "__main__":
    unittest.main()
