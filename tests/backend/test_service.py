import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from backend.models import ERROR, LINE_SYNCED, LookupOutcome, NOT_FOUND, SessionSnapshot
from unittest import mock

from backend import service as service_mod
from backend.service import LyricsService

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
LINES = [{"id": 0, "text": "x", "start_ms": 0, "end_ms": 1000, "words": []}]


def snap(title="Starboy", artist="The Weeknd", dur=230000, pos=1000, status="playing", key="Spotify.exe", **kw):
    d = dict(session_key=key, source_app=key, title=title, artist=artist, album="Album", duration_ms=dur,
             position_ms=pos, updated_unix_ms=int(time.time() * 1000), status=status, rate=1.0,
             can_play_pause=True, can_next=True, can_previous=True, can_seek=True, thumbnail_ref="thumb")
    d.update(kw)
    return SessionSnapshot(**d)


class FakeMedia:
    def __init__(self):
        self.current = None
        self.commands = []
        self.thumb = PNG
        self.polls = 0

    async def init(self):
        pass

    async def poll(self, now_ms):
        self.polls += 1
        return self.current

    async def read_thumbnail(self, ref):
        return self.thumb

    async def command(self, action, position_ms=None):
        self.commands.append((action, position_ms))
        return True


class FakeLookup:
    """Lookup replacement; per-title gates allow holding a lookup until the test releases it."""

    def __init__(self):
        self.results = {}
        self.gates = {}
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, artist, title, duration, source, client, cancelled=lambda: False):
        with self.lock:
            self.calls.append(title)
        g = self.gates.get(title)
        if g is not None:
            g.wait(5)
        r = self.results.get(title, "found")
        if r == "found":
            return LookupOutcome(LINE_SYNCED, LINES, {"lrclib_id": 1, "artist": artist, "title": title, "score": 0.97})
        if r == "error":
            return LookupOutcome(ERROR, [], None, network_error=True)
        if r == "crash":
            raise RuntimeError("boom")
        if r == "degraded":
            return LookupOutcome(NOT_FOUND, [], None, degraded=True)
        return LookupOutcome(NOT_FOUND, [], None)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(service_mod, "LOOKUP_DEBOUNCE_S", 0.0)  # debounce has its own test
        p.start()
        self.addCleanup(p.stop)
        self.dir = Path(tempfile.mkdtemp())
        self.events = []
        self.elock = threading.Lock()
        self.media = FakeMedia()
        self.lookup = FakeLookup()
        self.svc = LyricsService(self.emit, self.dir, media=self.media, lookup_fn=self.lookup, poll_interval=0.02)

    def tearDown(self):
        self.svc.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def emit(self, name, payload):
        with self.elock:
            self.events.append((name, payload))

    def evs(self, name=None):
        with self.elock:
            return [e for e in self.events if name is None or e[0] == name]

    def wait(self, pred, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.01)
        self.fail("condition not met; events=" + repr([(n, (p or {}).get("status")) for n, p in self.evs()]))

    def lyrics_statuses(self, tid=None):
        return [p["status"] for n, p in self.evs("lyrics.loaded") if tid is None or p["track_id"] == tid]

    # ------------------------------------------------------------------

    def test_start_stop_idempotent_and_no_session(self):
        self.svc.start()
        self.svc.start()
        self.wait(lambda: any(p == {"status": "no_session", "message": None} for n, p in self.evs("app.state")))
        self.assertIn(("track.changed", None), self.evs())
        t0 = time.monotonic()
        self.svc.stop()
        self.svc.stop()
        self.assertLess(time.monotonic() - t0, 2.5)
        n = len(self.evs())
        time.sleep(0.1)
        self.assertEqual(len(self.evs()), n)  # nothing emitted after stop

    def test_track_flow_order_artwork_and_state(self):
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: LINE_SYNCED in self.lyrics_statuses())
        tracks = [p for n, p in self.evs("track.changed") if p]
        tid = tracks[0]["track_id"]
        self.assertTrue(tid.startswith("t-"))
        self.assertIsNone(tracks[0]["artwork"])
        self.wait(lambda: any(p and p["artwork"] for n, p in self.evs("track.changed")))
        art = [p for n, p in self.evs("track.changed") if p and p["artwork"]][0]
        self.assertEqual(art["track_id"], tid)
        self.assertTrue(art["artwork"].startswith("data:image/png;base64,"))
        names = [n for n, p in self.evs()]
        self.assertLess(names.index("track.changed"), names.index("lyrics.loaded"))
        self.assertEqual(self.lyrics_statuses(tid)[:2], ["loading", LINE_SYNCED])
        self.assertTrue(any(p["track_id"] == tid and p["kind"] == "snap" for n, p in self.evs("clock.sync")))
        st = self.svc.command("app.get_state", {})
        self.assertTrue(st["ok"])
        self.assertEqual(set(st["data"]), {"track", "lyrics", "clock", "playback", "app", "sync", "pack"})
        self.assertEqual(st["data"]["lyrics"]["status"], LINE_SYNCED)
        self.assertEqual(st["data"]["app"]["status"], "ready")
        self.assertEqual(st["data"]["playback"]["track_id"], tid)

    def test_cached_second_time_and_new_track_id(self):
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: LINE_SYNCED in self.lyrics_statuses())
        self.media.current = snap(title="Other Song")
        self.wait(lambda: self.lookup.calls.count("Other Song") == 1 and self.lyrics_statuses().count(LINE_SYNCED) == 2)
        self.media.current = snap()
        self.wait(lambda: self.lyrics_statuses().count(LINE_SYNCED) == 3)
        self.assertEqual(self.lookup.calls.count("Starboy"), 1)  # served from cache
        ids = {p["track_id"] for n, p in self.evs("track.changed") if p}
        self.assertEqual(len(ids), 3)  # replaying the same song = new track instance

    def test_stale_async_result_dropped(self):
        gate = threading.Event()
        self.lookup.gates["Slow Song"] = gate
        self.media.current = snap(title="Slow Song")
        self.svc.start()
        self.wait(lambda: "Slow Song" in self.lookup.calls)
        slow_tid = [p for n, p in self.evs("track.changed") if p][0]["track_id"]
        self.media.current = snap(title="Fast Song")
        self.wait(lambda: LINE_SYNCED in self.lyrics_statuses())
        gate.set()
        time.sleep(0.3)
        self.assertEqual(self.lyrics_statuses(slow_tid), ["loading"])  # slow result never emitted

    def test_error_then_retry_emits_loading_and_clears_error(self):
        self.lookup.results["Starboy"] = "error"
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: ERROR in self.lyrics_statuses())
        errs = self.evs("app.error")
        self.assertEqual(errs[-1][1]["code"], "LRCLIB_NETWORK_ERROR")
        self.assertTrue(errs[-1][1]["recoverable"])
        tid = [p for n, p in self.evs("track.changed") if p][0]["track_id"]
        self.lookup.results["Starboy"] = "found"
        n_before = len(self.evs("lyrics.loaded"))
        r = self.svc.command("lyrics.retry", {"track_id": tid})
        self.assertEqual(r, {"ok": True, "error": None, "data": {"ignored": False}})
        # loading emitted immediately (before the re-fetch completes)
        self.assertEqual(self.evs("lyrics.loaded")[n_before][1]["status"], "loading")
        self.wait(lambda: LINE_SYNCED in self.lyrics_statuses())
        self.wait(lambda: self.evs("app.error")[-1][1] is None)
        self.assertEqual(self.svc.command("lyrics.retry", {"track_id": "t-other"})["data"], {"ignored": True})

    def test_error_cleared_on_track_change(self):
        self.lookup.results["Starboy"] = "error"
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: len(self.evs("app.error")) == 1)
        self.lookup.results["Next"] = "notfound"
        self.media.current = snap(title="Next")
        self.wait(lambda: self.evs("app.error")[-1][1] is None)
        self.wait(lambda: NOT_FOUND in self.lyrics_statuses())

    def test_lookup_crash_is_error_not_hang(self):
        self.lookup.results["Starboy"] = "crash"
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: ERROR in self.lyrics_statuses())
        self.assertEqual(self.evs("app.error")[-1][1]["code"], "LYRICS_LOOKUP_FAILED")

    def test_errors_not_cached(self):
        self.lookup.results["Starboy"] = "error"
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: ERROR in self.lyrics_statuses())
        self.media.current = snap(title="B")
        self.wait(lambda: "B" in self.lookup.calls)
        self.media.current = snap()
        self.wait(lambda: self.lookup.calls.count("Starboy") == 2)

    def test_player_commands_and_validation(self):
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: any(p for n, p in self.evs("track.changed")))
        ok = {"ok": True, "error": None, "data": {}}
        self.assertEqual(self.svc.command("player.toggle_play_pause", {}), ok)
        self.assertEqual(self.svc.command("player.next", {}), ok)
        self.assertEqual(self.svc.command("player.previous", None), ok)
        self.assertEqual(self.svc.command("player.seek", {"position_ms": 61000}), ok)
        self.assertEqual(self.media.commands, [("toggle_play_pause", None), ("next", None), ("previous", None), ("seek", 61000)])
        bad = [("player.seek", {"position_ms": "1"}), ("player.seek", {"position_ms": True}), ("player.seek", {"position_ms": -1}),
               ("player.seek", {}), ("player.seek", {"position_ms": 999_999}), ("player.next", {"x": 1}),
               ("lyrics.retry", {"track_id": 5}), ("lyrics.retry", {}), ("app.get_state", []), (5, {})]
        for name, payload in bad:
            with self.subTest(name=name, payload=payload):
                self.assertEqual(self.svc.command(name, payload), {"ok": False, "error": "INVALID_ARGUMENT", "data": None})
        self.assertEqual(self.svc.command("window.close", {})["error"], "UNKNOWN_COMMAND")

    def test_not_supported_and_no_session(self):
        self.media.current = snap(can_seek=False, can_next=False)
        self.svc.start()
        self.wait(lambda: any(p for n, p in self.evs("track.changed")))
        self.assertEqual(self.svc.command("player.seek", {"position_ms": 1000})["error"], "NOT_SUPPORTED")
        self.assertEqual(self.svc.command("player.next", {})["error"], "NOT_SUPPORTED")
        self.media.current = None
        self.wait(lambda: self.evs("track.changed")[-1][1] is None)
        self.assertEqual(self.svc.command("player.toggle_play_pause", {})["error"], "SESSION_NOT_FOUND")
        self.assertIsNone(self.svc.command("app.get_state", {})["data"]["track"])

    def test_command_before_start(self):
        self.assertEqual(self.svc.command("player.next", {})["error"], "SESSION_NOT_FOUND")
        self.assertEqual(self.svc.command("app.get_state", {})["data"]["app"]["status"], "starting")

    def test_pause_emits_playback_and_clock(self):
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: any(p for n, p in self.evs("clock.sync")))
        self.media.current = snap(status="paused", pos=5000, updated_unix_ms=int(time.time() * 1000))
        self.wait(lambda: any(p and p["status"] == "paused" for n, p in self.evs("playback.state")))
        self.wait(lambda: any(p["status"] == "paused" and p["position_ms"] == 5000 for n, p in self.evs("clock.sync")))
        seqs = [p["seq"] for n, p in self.evs("clock.sync")]
        self.assertEqual(seqs, sorted(set(seqs)))

    def test_duration_settles_same_track_id(self):
        self.lookup.results["Starboy"] = "notfound"
        self.media.current = snap(dur=None)
        self.svc.start()
        self.wait(lambda: NOT_FOUND in self.lyrics_statuses())
        self.lookup.results["Starboy"] = "found"
        self.media.current = snap(dur=230000)
        self.wait(lambda: LINE_SYNCED in self.lyrics_statuses())
        tracks = [p for n, p in self.evs("track.changed") if p]
        self.assertEqual(len({p["track_id"] for p in tracks}), 1)
        self.assertEqual(tracks[-1]["duration_ms"], 230000)

    def test_duration_change_after_found_relooks_up(self):
        self.media.current = snap(dur=180000)  # stale end_time from the previous video
        self.svc.start()
        self.wait(lambda: LINE_SYNCED in self.lyrics_statuses())
        self.media.current = snap(dur=230000)
        self.wait(lambda: self.lookup.calls.count("Starboy") == 2 and self.lyrics_statuses().count(LINE_SYNCED) == 2)
        self.assertEqual(len({p["track_id"] for n, p in self.evs("track.changed") if p}), 1)
        self.media.current = snap(dur=230900)  # jitter below the threshold: no new lookup
        time.sleep(0.2)
        self.assertEqual(self.lookup.calls.count("Starboy"), 2)

    def test_degraded_not_found_not_cached(self):
        self.lookup.results["Starboy"] = "degraded"
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: NOT_FOUND in self.lyrics_statuses())
        self.media.current = snap(title="B")
        self.wait(lambda: "B" in self.lookup.calls)
        self.media.current = snap()
        self.wait(lambda: self.lookup.calls.count("Starboy") == 2)

    def test_bad_artwork_never_emitted(self):
        self.media.thumb = b"<html>not an image"
        self.media.current = snap()
        self.svc.start()
        self.wait(lambda: LINE_SYNCED in self.lyrics_statuses())
        time.sleep(0.2)
        self.assertTrue(all(p["artwork"] is None for n, p in self.evs("track.changed") if p))


if __name__ == "__main__":
    unittest.main()
