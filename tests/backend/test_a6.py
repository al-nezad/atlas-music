"""A6 / Hard rule 0: timing-safe candidate choice and AutoSync wide search."""

import json
import unittest

import numpy as np

from backend.autosync import FPS, LOCKED, MEASURING, coarse_lag
from backend.lookup import lookup
from backend.models import LINE_SYNCED, WORD_SYNCED
from backend.timing import align_lines, retime_words, timing_agreement

from .helpers import FIXTURES
from .test_autosync import FakeSep, make
from .test_lrclib_lookup import FakeClient


# These tests exercise the legacy onset AutoSync; pin the global aligner to shadow mode
# (default became "on" in sync-v2) so legacy keeps driving the emitted offsets here.
import os as _os
_PREV_ALIGN = None
def setUpModule():
    global _PREV_ALIGN
    _PREV_ALIGN = _os.environ.get("ATLASMUSIC_ALIGN")
    _os.environ["ATLASMUSIC_ALIGN"] = "shadow"
def tearDownModule():
    if _PREV_ALIGN is None: _os.environ.pop("ATLASMUSIC_ALIGN", None)
    else: _os.environ["ATLASMUSIC_ALIGN"] = _PREV_ALIGN



def _fmt(ms):
    return f"[{ms // 60000:02d}:{(ms % 60000) / 1000:05.2f}]"


def rain_records():
    """The two real LRCLIB records for Pitbull "Rain Over Me" (times real, text replaced by token hashes)."""
    out = []
    for r in json.loads((FIXTURES / "rain_over_me.json").read_text()):
        d = {"id": r["id"], "trackName": r["trackName"], "artistName": r["artistName"], "albumName": None,
             "duration": r["duration"], "instrumental": False, "plainLyrics": None, "syncedLyrics": None,
             "lyricsfile": None, "hasWordSync": r["hasWordSync"]}
        if r["status"] == "word_synced":
            y = ["lines:"]
            for ln in r["lines"]:
                y += [f"- text: '{ln['t']}'", f"  start_ms: {ln['s']}", f"  end_ms: {ln['e']}", "  words:"]
                y += [f"  - text: '{w} '\n    start_ms: {s}" for w, s in ln["w"]]
            d["lyricsfile"] = "\n".join(y) + "\n"
        d["syncedLyrics"] = "\n".join(_fmt(ln["s"]) + ln["t"] for ln in r["lines"]) + "\n"
        out.append(d)
    return out


class CandidateTimingTests(unittest.TestCase):
    QUERY = ("PitbullVEVO", "Pitbull - Rain Over Me ft. Marc Anthony", 233801, "MSEdge")

    def test_rain_over_me_keeps_video_timing(self):
        video, album = rain_records()
        out = lookup(*self.QUERY, FakeClient([[album, video], [], [], []]))
        self.assertEqual(out.match["lrclib_id"], 9084870)  # duration-closest record's timing
        self.assertAlmostEqual(out.lines[0]["start_ms"], 10330, delta=5)
        # album record is consistently ~10 s early but its per-line deltas scatter (MAD ~200 ms > 150 ms):
        # not consistent enough to re-time words -> line sync with the video timing (Hard rule 0)
        self.assertEqual(out.status, LINE_SYNCED)
        self.assertTrue(out.hints["timing_disagree"])

    def test_rain_over_me_alignment_numbers(self):
        video, album = rain_records()
        from backend.lrclib import parse_record
        from backend.parser import build_lyrics
        _, lv = build_lyrics(parse_record(video), 233801, True)
        _, la = build_lyrics(parse_record(album), 233801, True)
        pairs, med, mad = timing_agreement(lv, la)
        self.assertGreater(len(pairs), 60)
        self.assertAlmostEqual(med, -10040, delta=150)

    def test_rain_over_me_words_retimed_when_consistent(self):
        # album-timed word data that is a *consistent* -10 s shift of the video timing (+-40 ms jitter):
        # words are re-timed onto the video record's lines -> word_synced with the video timing
        from backend.lrclib import parse_record
        from backend.parser import build_lyrics
        video, album = rain_records()
        _, lv = build_lyrics(parse_record(video), 233801, True)
        _, la = build_lyrics(parse_record(album), 233801, True)
        pairs = dict(align_lines(lv, la))
        rng = np.random.default_rng(5)
        y = ["lines:"]
        for i, ln in enumerate(lv):
            s0 = ln["start_ms"] - 10000 + int(rng.integers(-40, 40))
            span = ln["end_ms"] - ln["start_ms"]
            y += [f"- text: '{ln['text']}'", f"  start_ms: {s0}", f"  end_ms: {s0 + span}", "  words:"]
            src = la[pairs[i]] if i in pairs and la[pairs[i]]["words"] else None
            toks = ln["text"].split()
            rel = ([w["start_ms"] - src["start_ms"] for w in src["words"]][: len(toks)] if src else [])
            rel += [300 * k for k in range(len(rel), len(toks))]
            rel = [min(max(0, r), span) for r in rel]
            for k in range(1, len(rel)):
                rel[k] = max(rel[k], rel[k - 1])
            y += [f"  - text: '{t} '\n    start_ms: {s0 + r}" for t, r in zip(toks, rel)]
        album["lyricsfile"] = "\n".join(y) + "\n"
        out = lookup(*self.QUERY, FakeClient([[album, video], [], [], []]))
        self.assertEqual((out.status, out.match["lrclib_id"]), (WORD_SYNCED, 9084870))
        self.assertAlmostEqual(out.lines[0]["start_ms"], 10330, delta=5)  # video timing kept
        for ln in out.lines:
            self.assertTrue(ln["words"])
            for w in ln["words"]:
                self.assertTrue(ln["start_ms"] <= w["start_ms"] <= w["end_ms"] <= ln["end_ms"])

    def test_retime_helper(self):
        base = [{"text": "a b", "start_ms": 10000, "end_ms": 12000}, {"text": "c d", "start_ms": 12000, "end_ms": 13000}]
        src = [{"text": "a b", "start_ms": 0, "end_ms": 2000, "words": [{"text": "a", "start_ms": 0}, {"text": "b", "start_ms": 500}]},
               {"text": "c d", "start_ms": 2000, "end_ms": 4000, "words": [{"text": "c", "start_ms": 2000}, {"text": "d", "start_ms": 3500}]}]
        out = retime_words(base, src, align_lines(base, src))
        self.assertEqual([(w["start_ms"], w["end_ms"]) for w in out[0]["words"]], [(10000, 10500), (10500, 12000)])
        self.assertEqual(out[1]["words"][1]["start_ms"], 13000)  # clipped to the target line span


def lines_irregular(n=30, seed=4):
    rng = np.random.default_rng(seed)
    starts = np.cumsum(rng.uniform(2.8, 5.0, n)) + 5.0
    gaps = rng.uniform(0.4, 1.0, n)
    ends = np.append(starts[1:], starts[-1] + 4.0) - 0.0
    return starts, ends, gaps


def env_with_shift(starts, ends, shift_s, total_s, seed=0):
    rng = np.random.default_rng(seed)
    db = -50 + rng.normal(0, 1.0, int(total_s * FPS))
    for s, e in zip(starts, ends):
        a, b = int((s + shift_s) * FPS), int((s + shift_s + 0.8 * (e - s)) * FPS)
        db[max(a, 0):max(b, 0)] = -12 + rng.normal(0, 1.5, max(0, min(b, db.size) - max(a, 0)))
    return db


class WideSearchTests(unittest.TestCase):
    def _run(self, full_env, starts, ends, wide=True, windows=None):
        a, ev = make(None)
        a._wide, a._lag_hi_s = wide, 15.0
        x = np.zeros((2, 20 * 1000), np.float32)
        for w0 in windows or range(0, 61, 8):
            a._sep = FakeSep(full_env[w0 * FPS:(w0 + 20) * FPS])
            a.process_window(x, 1000, float(w0), [int(s * 1000) for s in starts], [int(e * 1000) for e in ends])
        return a, ev

    def test_intro_shift_plus_10s_locks(self):
        starts, ends, _ = lines_irregular()
        env = env_with_shift(starts, ends, 10.0, 120)
        a, ev = self._run(env, starts, ends)
        state, off, conf, n = a._est.estimate()
        self.assertEqual(state, LOCKED)
        self.assertAlmostEqual(off, 10000, delta=150)
        self.assertAlmostEqual(a.coarse[-1]["lag_s"], 10.0, delta=0.3)
        self.assertAlmostEqual(ev[-1][1]["offset_ms"], off, delta=40)

    def test_no_false_lock_on_noise(self):
        starts, ends, _ = lines_irregular()
        rng = np.random.default_rng(9)
        env = -30 + 10 * rng.standard_normal(120 * FPS)
        a, _ = self._run(env, starts, ends)
        self.assertNotEqual(a._est.estimate()[0], LOCKED)

    def test_no_lock_when_vocals_unrelated_to_lines(self):
        starts, ends, _ = lines_irregular()
        other_s, other_e, _ = lines_irregular(seed=11)
        env = env_with_shift(other_s, other_e, 0.0, 120)
        a, _ = self._run(env, starts, ends)
        self.assertNotEqual(a._est.estimate()[0], LOCKED)

    def test_zero_conf_runs_trigger_wide_search(self):
        starts, ends, _ = lines_irregular()
        env = env_with_shift(starts, ends, 10.0, 120)
        a, _ = self._run(env, starts, ends, wide=False)
        self.assertTrue(a._wide)
        self.assertEqual(a._est.estimate()[0], LOCKED)
        self.assertAlmostEqual(a._est.estimate()[1], 10000, delta=150)

    def test_triggers_from_hints(self):
        a, _ = make(None)
        a._switch_track({"track_id": "t-2", "starts_ms": [1000], "key": "k", "cached": None,
                         "hints": {"lrc_duration_ms": 234000, "timing_disagree": False}, "media_duration_ms": 244000})
        self.assertTrue(a._wide)
        self.assertAlmostEqual(a._lag_hi_s, 15.0)
        a._switch_track({"track_id": "t-3", "starts_ms": [1000], "key": "k", "cached": None,
                         "hints": {"lrc_duration_ms": 233900, "timing_disagree": False}, "media_duration_ms": 233801})
        self.assertFalse(a._wide)
        a._switch_track({"track_id": "t-4", "starts_ms": [1000], "key": "k", "cached": None,
                         "hints": {"lrc_duration_ms": 200000, "timing_disagree": True}, "media_duration_ms": 230000})
        self.assertTrue(a._wide)
        self.assertAlmostEqual(a._lag_hi_s, 35.0)

    def test_coarse_lag_function(self):
        starts, ends, _ = lines_irregular()
        t = np.arange(0, 60, 1 / 20)
        act = np.zeros_like(t)
        for s, e in zip(starts, ends):
            act[(t >= s + 7.5) & (t < s + 7.5 + 0.8 * (e - s))] = 1
        lag, peak, runner = coarse_lag(t, act, starts, ends, 15.0)
        self.assertAlmostEqual(lag, 7.5, delta=0.1)
        self.assertGreater(peak, 1.15 * runner)
        lag, _, _ = coarse_lag(t, np.zeros_like(t), starts, ends, 15.0)
        self.assertIsNone(lag)


if __name__ == "__main__":
    unittest.main()


class LockGatingTests(unittest.TestCase):
    """User report (On The Floor): noisy estimates were locked and moved lyrics 0.7 s around."""

    def test_noisy_estimates_never_lock_or_emit_values(self):
        from .test_autosync import STARTS_MS, synth_env, window
        rng = np.random.default_rng(21)
        a, ev = make(None)
        for run in range(6):  # each window: onsets scattered -400..+400 ms around the lines
            a._sep = FakeSep(synth_env([s / 1000 - 5.0 + d for s, d in zip(STARTS_MS, rng.uniform(-0.4, 0.4, 8))],
                                       seed=run))
            a.process_window(*window(), 5.0, STARTS_MS)
        self.assertTrue(all(p["state"] == MEASURING and p["offset_ms"] == 0 for _, p in ev))
        self.assertIsNone(a._locked_ms)

    def test_hysteresis_after_lock(self):
        from .test_autosync import STARTS_MS, synth_env, window
        a, ev = make(None)

        def run(shift):
            a._sep = FakeSep(synth_env([s / 1000 - 5.0 + shift for s in STARTS_MS]))
            a._est = type(a._est)()  # fresh deltas per scenario (as if the song moved)
            return a.process_window(*window(), 5.0, STARTS_MS)

        run(0.2)
        self.assertEqual(a._locked_ms, 200)
        run(0.23)  # 30 ms away: not a move
        self.assertEqual(a._locked_ms, 200)
        run(0.5)  # 300 ms away once: pending only
        self.assertEqual(a._locked_ms, 200)
        run(0.5)  # second consecutive run: move
        self.assertEqual(a._locked_ms, 500)
        self.assertEqual([p["offset_ms"] for _, p in ev if p["state"] == LOCKED], [200, 500])


def _lrc(starts_ms):
    return "\n".join(f"[{s // 60000:02d}:{(s % 60000) / 1000:05.2f}]line {i}" for i, s in enumerate(starts_ms)) + "\n"


def _rec(rid, starts_ms, duration=218.0):
    return {"id": rid, "trackName": "Love Me Not", "artistName": "Ravyn Lenae", "albumName": None,
            "duration": duration, "instrumental": False, "plainLyrics": "line a\nline b",
            "syncedLyrics": _lrc(starts_ms), "lyricsfile": None, "hasWordSync": False}


FAKE = [i * 5200 for i in range(40)]  # 0, 5.2, 10.4 ... s: generated, not measured
REAL = [int(t) for t in 9000 + np.cumsum(np.random.default_rng(7).uniform(2200, 6400, 40))]  # measured-looking


class GeneratedTimingTests(unittest.TestCase):
    """Live case: Ravyn Lenae "Love Me Not" matched #29753484 with lines at 0, 5.2, 10.4, 15.6 ... s."""

    Q = ("Ravyn Lenae", "Ravyn Lenae - Love Me Not (Official Music Video)", 218660, "MSEdge")

    def test_detector(self):
        from backend.timing import is_generated
        self.assertTrue(is_generated([{"start_ms": s} for s in FAKE]))
        jitter = [s + (10 if i % 2 else -10) for i, s in enumerate(FAKE)]  # gaps 40 ms apart: still generated
        self.assertTrue(is_generated([{"start_ms": s} for s in jitter]))
        self.assertTrue(is_generated([{"start_ms": s} for s in [0, 3000, 6000, 9000, 12000, 15000, 18000, 23000,
                                                                29000, 31000]]))
        self.assertFalse(is_generated([{"start_ms": s} for s in REAL]))
        self.assertFalse(is_generated([{"start_ms": s} for s in [0, 1000, 2000]]))  # too short to judge

    def test_real_timed_record_preferred_even_if_duration_further(self):
        out = lookup(*self.Q, FakeClient([[_rec(29753484, FAKE, 218.7), _rec(111, REAL, 216.0)], [], [], []]))
        self.assertEqual((out.status, out.match["lrclib_id"]), (LINE_SYNCED, 111))
        self.assertAlmostEqual(out.lines[0]["start_ms"], REAL[0], delta=5)

    def test_only_generated_records_give_unsynced(self):
        out = lookup(*self.Q, FakeClient([[_rec(29753484, FAKE, 218.7)], [], [], []]))
        self.assertEqual((out.status, out.match["lrclib_id"]), ("unsynced", 29753484))
        self.assertTrue(all(l["start_ms"] is None and l["end_ms"] is None and l["words"] == [] for l in out.lines))


class GeneratedTimingLiveShapeTests(unittest.TestCase):
    def test_live_record_shape_detected(self):
        from backend.timing import is_generated
        live = [0, 5200, 10400, 15600, 20800, 26200, 33000, 38800, 44600, 50200, 56000, 61800, 67400, 74200,
                77600, 81200, 84600, 91400, 97000, 102800]  # #29753484 (times only)
        self.assertTrue(is_generated([{"start_ms": s} for s in live]))
        shifted = [s + 9000 for s in live]  # same grid, not starting at 0: still synthetic
        self.assertTrue(is_generated([{"start_ms": s} for s in shifted]))
        self.assertFalse(is_generated([{"start_ms": s} for s in REAL]))
