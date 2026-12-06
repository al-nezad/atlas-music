"""A9 intro gate: model-free vocal-onset detector (synthetic audio) and the release rules in AutoSync."""

import os
import unittest
from unittest import mock

import numpy as np

from backend.align.synth_audio import SR, effects, instrumental, place, singing, speech
from backend.align.vocal_gate import VocalOnsetGate
from backend.autosync import PROVISIONAL, UNAVAILABLE, WAITING_VOCALS, AutoSync, VocalEnvelope


def detect(y, chunk=4000):
    g = VocalOnsetGate()
    y = y + np.random.default_rng(9).standard_normal(y.size).astype(np.float32) * 0.002
    for a in range(0, y.size, chunk):
        g.push(y[a:a + chunk], SR, a / SR)
    return g.onset_s


class DetectorTests(unittest.TestCase):
    def test_26s_instrumental_intro(self):
        for seed in (1, 2, 3):
            rng = np.random.default_rng(seed)
            t = detect(place(50, (0, instrumental(50, rng)), (26, singing(24, rng))))
            self.assertIsNotNone(t)
            self.assertAlmostEqual(t, 26.0, delta=0.5)

    def test_spoken_intro_is_not_singing(self):
        rng = np.random.default_rng(4)
        t = detect(place(50, (0, instrumental(50, rng)), (3, speech(8, rng)), (26, singing(24, rng))))
        self.assertAlmostEqual(t, 26.0, delta=0.5)

    def test_a_cappella_start(self):
        rng = np.random.default_rng(5)
        self.assertAlmostEqual(detect(place(20, (0.5, singing(19, rng)))), 0.5, delta=0.5)

    def test_sound_effect_transients(self):
        rng = np.random.default_rng(6)
        self.assertIsNone(detect(place(40, (0, instrumental(40, rng)), (0, effects(40, rng)))))

    def test_no_vocals_song(self):
        rng = np.random.default_rng(7)
        self.assertIsNone(detect(place(40, (0, instrumental(40, rng)))))

    def test_cpu_budget(self):
        import time
        rng = np.random.default_rng(8)
        y = place(30, (0, instrumental(30, rng)), (10, singing(20, rng)))
        # CPU time of this thread, not wall time: wall time also counts other processes on a busy machine
        # (the check failed at 3.07 % while live tests + Demucs were running). Best of 3 runs.
        best = min(self._cpu_of(detect, y) for _ in range(3))
        self.assertLess(best / 30.0, 0.03)  # < 3 % of one core for 30 s of audio

    @staticmethod
    def _cpu_of(fn, arg):
        import time
        t = time.thread_time()
        fn(arg)
        return time.thread_time() - t


INFO = {"track_id": "t-1", "starts_ms": [26_000, 30_000, 34_000], "ends_ms": [30_000, 34_000, 38_000],
        "key": "k", "cached": None, "media_duration_ms": 218_700, "title": "Song (Official Music Video)",
        "hints": {"lrc_duration_ms": 193_000}}


class FakeRing:
    """Serves 1 s chunks of a 16 kHz track; wall ms == media ms * 1 (clock anchored at 0)."""
    sr = SR

    def __init__(self, y):
        self.y, self.now = y, 0.0

    def snapshot(self, seconds):
        b = int(self.now * SR)
        a = max(0, b - int(seconds * SR))
        if b <= a:
            return None
        return self.y[a:b][None, :], a / SR * 1000


def gate_autosync(info=INFO, enabled=True, core_gate=True, pack=False):
    emitted = []
    import backend.autosync as A
    A.CORE_GATE = core_gate  # the core gate is off by default; most tests exercise its logic
    with mock.patch.dict(os.environ, {"ATLASMUSIC_ALIGN": "on"}):
        a = AutoSync(lambda n, p: emitted.append(p), lambda: info, separator=VocalEnvelope(), capture=True,
                     now_ms=lambda: 0.0)
    a.set_enabled(enabled)
    if enabled:
        a._sep_reason = (lambda: None) if pack else (lambda: "pack_absent")  # core-only gate unless pack=True
    a._tid = "t-1"
    a.on_clock({"track_id": "t-1", "position_ms": 0, "anchor_unix_ms": 0, "rate": 1.0, "status": "playing",
                "seq": 1, "kind": "snap"})
    a._switch_track(info)
    return a, emitted


def run(a, ring, until_s, step=0.25):
    a._ring = ring
    t = 0.0
    while t < until_s:
        t += step
        ring.now = t
        a._intro_feed()
        a._intro_tick(t)


class ReleaseRuleTests(unittest.TestCase):
    def test_waiting_then_vocal_onset_release(self):
        rng = np.random.default_rng(1)
        y = place(60, (0, instrumental(60, rng)), (26.0 + 25.7, singing(8, rng)))  # vocals 25.7 s after LRC
        a, emitted = gate_autosync()
        run(a, FakeRing(y), 20)
        self.assertEqual(emitted[-1]["state"], WAITING_VOCALS)
        self.assertEqual(emitted[-1]["gate"]["lrc_first_ms"], 26_000)
        self.assertEqual(emitted[-1]["offset_ms"], 0)
        run(a, FakeRing(y), 56)
        p = [e for e in emitted if e["state"] == PROVISIONAL][0]
        self.assertEqual(p["reason"], "vocal_onset")
        self.assertAlmostEqual(p["offset_ms"], 25_700, delta=500)

    def test_onset_outside_window_is_ignored(self):
        rng = np.random.default_rng(2)
        # a sung skit at 5-12 s (before lrc_first - 3 s), real vocals at 27.5 s (before the 3 s MV hold ends)
        y = place(45, (0, instrumental(45, rng)), (5, singing(7, rng)), (27.5, singing(10, rng)))
        info = dict(INFO, media_duration_ms=200_000, hints={"lrc_duration_ms": 200_000})
        a, emitted = gate_autosync(info)
        run(a, FakeRing(y), 40)
        p = [e for e in emitted if e["state"] == PROVISIONAL]
        self.assertTrue(p)
        self.assertAlmostEqual(p[0]["offset_ms"], 1_800, delta=500)

    def test_failsafe_never_holds_forever(self):
        rng = np.random.default_rng(3)
        y = place(80, (0, instrumental(80, rng)))  # no vocals at all
        info = dict(INFO, media_duration_ms=193_000, title="Song (Official Audio)")  # no gap, not an MV
        a, emitted = gate_autosync(info)
        fs = a._intro["failsafe"]
        self.assertAlmostEqual(fs, 26.0 + 3.0, delta=0.01)  # core gate: line 1 + 3 s
        run(a, FakeRing(y), fs + 1.0)
        self.assertEqual(a._intro["state"], "released")
        self.assertNotEqual(emitted[-1]["state"], WAITING_VOCALS)  # album timing from here on
        self.assertFalse(any(e["state"] == PROVISIONAL for e in emitted))

    def test_long_gap_without_vocals_releases_with_D(self):
        rng = np.random.default_rng(3)
        y = place(80, (0, instrumental(80, rng)))
        a, emitted = gate_autosync()  # INFO: MV, D = 25.7 s
        run(a, FakeRing(y), 26.0 + 25.7 + 1.0)
        p = [e for e in emitted if e["state"] == PROVISIONAL]
        self.assertEqual((p[0]["reason"], p[0]["offset_ms"]), ("duration_gap", 26_700))  # D + 1.0 s

    def test_seek_back_before_first_line_rearms(self):
        a, emitted = gate_autosync()
        a._intro["state"] = "released"  # e.g. failsafe released, no offset known
        a._intro_rearm_after_seek(10.0)
        self.assertEqual(a._intro["state"], "waiting")
        a._intro_tick(10.0)
        self.assertEqual(emitted[-1]["state"], WAITING_VOCALS)

    def test_non_mv_window_is_shorter(self):
        a, _ = gate_autosync(dict(INFO, title="Song (Official Audio)"))
        self.assertAlmostEqual(a._intro["failsafe"], 26.0 + 25.7 + 8.0, delta=0.01)

    def test_release_is_biased_late_never_early(self):
        a, emitted = gate_autosync()
        a._vgate.onset_s = 40.0
        a._intro_tick(40.5)
        p = emitted[-1]
        self.assertEqual(p["state"], PROVISIONAL)
        self.assertEqual(p["offset_ms"], 14_300)  # onset - lrc_first + 0.3 s release lag

    def test_provisional_engine_never_earlier_than_onset(self):
        a, emitted = gate_autosync()
        a._vgate.onset_s = 40.0
        a._intro_tick(40.5)
        a._align.offset_now = lambda t: (13_000, 0.5, 4, "provisional")
        a._align_publish(41.0)
        self.assertEqual(emitted[-1]["offset_ms"], 14_300)
        a._align.offset_now = lambda t: (13_000, 0.9, 12, "locked")
        a._align_publish(42.0)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["offset_ms"]), ("locked", 13_000))  # a lock wins

    def test_resume_from_pause_before_first_line_regates(self):
        a, emitted = gate_autosync()
        a._intro["state"] = "released"
        a.on_clock({"track_id": "t-1", "position_ms": 5000, "anchor_unix_ms": 5000, "rate": 1.0,
                    "status": "playing", "seq": 3, "kind": "snap"})  # resume after a pause at 5 s
        self.assertTrue(a._kick_intro)
        a._kick_intro = False
        a._intro_rearm_after_seek(5.0)
        self.assertEqual(a._intro["state"], "waiting")

    def test_auto_sync_off_never_listens(self):
        a, emitted = gate_autosync(enabled=False)
        self.assertIsNone(a._intro)  # no gate, no capture
        self.assertFalse(a._intro_tick(10.0))
        self.assertEqual((emitted[-1]["state"], emitted[-1]["reason"]), (UNAVAILABLE, "disabled"))


if __name__ == "__main__":
    unittest.main()


class PackAgreementTests(unittest.TestCase):
    """With the pack, an onset that matches neither line 1 nor the duration gap waits for the aligner."""

    def _a(self, D_ms):
        info = dict(INFO, media_duration_ms=193_000 + D_ms, title="Song (Official Audio)")
        a, emitted = gate_autosync(info, pack=True)
        a._align.line1_phon_z = lambda off: None  # no phonetic posteriors in these synthetic cases
        return a, emitted

    def test_intro_adlib_before_line1_waits(self):
        a, emitted = self._a(0)
        a._venv.onset_s = 26.0 - 1.5  # ad-lib 1.5 s before line 1
        self.assertTrue(a._intro_tick(25.0))
        self.assertEqual(emitted[-1]["state"], WAITING_VOCALS)
        self.assertTrue(a._venv.need_break)

    def test_onset_at_line1_releases(self):
        a, emitted = self._a(0)
        a._venv.onset_s = 26.2
        a._intro_tick(26.5)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["reason"]), (PROVISIONAL, "vocal_onset"))

    def test_large_duration_gap_requires_onset_near_gap(self):
        a, emitted = self._a(12_000)  # MV 12 s longer than the LRC
        a._venv.onset_s = 26.1      # vocals right at line 1: suspicious, the gap says ~38 s
        a._intro_tick(26.5)
        self.assertEqual(emitted[-1]["state"], WAITING_VOCALS)
        a._venv.onset_s = 37.8
        a._intro_tick(38.0)
        self.assertEqual(emitted[-1]["state"], PROVISIONAL)
        self.assertAlmostEqual(emitted[-1]["offset_ms"], 12_100, delta=10)

    def test_without_pack_onset_alone_releases(self):
        a, emitted = gate_autosync(dict(INFO, title="Song (Official Audio)", media_duration_ms=193_000))
        a._sep_reason = lambda: "pack_absent"
        self.assertAlmostEqual(a._intro["failsafe"], 26.0 + 3.0, delta=0.01)  # core, no long intro: short hold
        a._vgate.onset_s = 24.5
        a._intro_tick(25.0)
        self.assertEqual(emitted[-1]["state"], PROVISIONAL)


class CoreGateDefaultOffTests(unittest.TestCase):
    def test_without_pack_no_gate_by_default(self):
        import importlib
        import backend.autosync as A
        A.CORE_GATE = False
        try:
            a, emitted = gate_autosync(core_gate=False)
            self.assertIsNone(a._intro)
            self.assertFalse(any(e["state"] == WAITING_VOCALS for e in emitted))
        finally:
            A.CORE_GATE = os.environ.get("ATLASMUSIC_CORE_GATE", "0") == "1"

    def test_pack_path_gates_by_default(self):
        import backend.autosync as A
        a, emitted = gate_autosync(core_gate=False, pack=True)
        self.assertIsNotNone(a._intro)

    def test_phonetic_mismatch_keeps_waiting(self):
        a, emitted = gate_autosync(dict(INFO, media_duration_ms=193_000, title="x (Official Audio)"), pack=True)
        a._align.line1_phon_z = lambda off: 0.5  # first sung text does not look like lines 1-2
        a._venv.onset_s = 26.2
        a._intro_tick(26.6)
        self.assertEqual(emitted[-1]["state"], WAITING_VOCALS)
        a._align.line1_phon_z = lambda off: 3.4
        a._venv.need_break = False
        a._venv.onset_s = 26.4
        a._intro_tick(27.0)
        self.assertEqual(emitted[-1]["state"], PROVISIONAL)


class NoFlipFlopTests(unittest.TestCase):
    def test_onset_provisional_is_not_overwritten_by_measuring(self):
        """Installed-app trace (Pitbull MV): provisional(vocal_onset) and measuring alternated every run."""
        from .test_align_live import SliceSep
        a, emitted = gate_autosync()
        a._vgate.onset_s = 26.0
        a._intro_tick(26.5)
        a._sep = SliceSep(np.zeros(100_000))
        x = np.zeros((2, 10_000), np.float32)
        for t in (30, 33, 36):
            a.process_window(x, 1000, t - 10, INFO["starts_ms"], INFO["ends_ms"])
            a._intro_tick(float(t))
        states = [e["state"] for e in emitted[emitted.index(next(e for e in emitted if e["state"] == PROVISIONAL)):]]
        self.assertEqual(set(states), {PROVISIONAL}, states)


def tearDownModule():
    import backend.autosync as A
    A.CORE_GATE = os.environ.get("ATLASMUSIC_CORE_GATE", "0") == "1"


class MvReleaseTests(unittest.TestCase):
    def test_long_duration_gap_releases_with_offset_D(self):
        info = dict(INFO, media_duration_ms=193_000 + 12_000, title="Song (Official Music Video)")
        a, emitted = gate_autosync(info, pack=True)
        a._align.line1_phon_z = lambda off: None
        self.assertTrue(a._intro_tick(26.0 + 12.0 + 0.2))   # still waiting just before line 1 + D + 0.5
        self.assertEqual(emitted[-1]["state"], WAITING_VOCALS)
        a._intro_tick(26.0 + 12.0 + 0.6)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["reason"], emitted[-1]["offset_ms"]),
                         (PROVISIONAL, "duration_gap", 13_000))  # D + 1.0 s late bias (GATE_D_LAG_S)

    def test_d_release_moves_later_to_the_first_sung_phrase(self):
        info = dict(INFO, media_duration_ms=193_000 + 4_660, title="Song (Official Music Video)")
        a, emitted = gate_autosync(info, pack=True)
        a._align.line1_phon_z = lambda off: None
        a._intro_tick(26.0 + 4.66 + 0.6)
        self.assertEqual(emitted[-1]["offset_ms"], 5_660)  # D + 1.0 s (GATE_D_LAG_S)
        a._venv.onset_s = 26.0 + 5.6  # the singer actually starts ~1 s after the D estimate
        a._intro_tick(26.0 + 6.0)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["offset_ms"]), (PROVISIONAL, 5_900))

    def test_mv_without_gap_holds_at_most_3s(self):
        info = dict(INFO, media_duration_ms=193_000, title="Song (Official Music Video)")
        a, emitted = gate_autosync(info, pack=True)
        self.assertAlmostEqual(a._intro["failsafe"], 26.0 + 3.0, delta=0.01)


class MvLine1Tests(unittest.TestCase):
    def test_line1_at_zero_anchors_to_first_sung_phrase(self):
        info = dict(INFO, starts_ms=[0, 4000, 8000], ends_ms=[4000, 8000, 12000], media_duration_ms=193_000,
                    title="Song (Official Music Video)")
        a, emitted = gate_autosync(info, pack=True)
        a._align.line1_phon_z = lambda off: None
        self.assertTrue(a._intro["l1_unreliable"])
        self.assertTrue(a._intro_tick(5.0))  # no short hold at 0 + 3 s
        self.assertEqual(emitted[-1]["state"], WAITING_VOCALS)
        a._venv.onset_s = 22.45
        a._intro_tick(22.8)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["offset_ms"]), (PROVISIONAL, 22_750))

    def test_voice_at_line1_but_wrong_text_waits(self):
        info = dict(INFO, media_duration_ms=193_000, title="Song (Official Video)")
        a, emitted = gate_autosync(info, pack=True)
        a._venv.activity = lambda lo, hi: (0.9, 1.0)        # someone is singing at line 1 ...
        a._align.line1_phon_z = lambda off: 0.4             # ... but not line 1's words
        self.assertTrue(a._intro_tick(26.0 + 3.5))
        self.assertTrue(a._intro.get("intro_mode"))
        self.assertEqual(emitted[-1]["state"], WAITING_VOCALS)

    def test_voice_and_text_at_line1_releases_at_hold(self):
        info = dict(INFO, media_duration_ms=193_000, title="Song (Official Video)")
        a, emitted = gate_autosync(info, pack=True)
        a._venv.activity = lambda lo, hi: (0.9, 1.0)
        a._align.line1_phon_z = lambda off: 4.0
        a._intro_tick(26.0 + 3.5)
        self.assertEqual(a._intro["state"], "released")


class UnverifiedTests(unittest.TestCase):
    def test_untrusted_line1_failsafe_goes_unsynced_until_lock(self):
        info = dict(INFO, starts_ms=[0, 5200, 10400, 15600, 20800, 26000], ends_ms=[5200, 10400, 15600, 20800,
                    26000, 31200], media_duration_ms=193_000, title="Song (Official Music Video)")
        a, emitted = gate_autosync(info, pack=True)
        a._align.line1_phon_z = lambda off: None
        self.assertTrue(a._intro["lrc_untrusted"])  # evenly spaced, generated timestamps
        a._intro_tick(a._intro["failsafe"] + 0.5)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["reason"]), (UNAVAILABLE, "unverified"))
        self.assertEqual(a._idle()[0], UNAVAILABLE)  # stays unsynced while nothing is verified
        a._align.offset_now = lambda t: (22_450, 0.95, 12, "locked")
        a._align_publish(60.0)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["offset_ms"]), ("locked", 22_450))
