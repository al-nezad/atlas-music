import json
import threading
import time
import unittest

from app.audio_ctl import AudioController, decide
from app.delivery import EventHub

SETTINGS = {'offset_ms': 0, 'mode': 'fullscreen', 'always_on_top': False}


def pulse(i):
    return {'level': 0.5, 'bass': 0.4, 'beat': i % 4 == 0, 'strength': 0.7, 'seq': i}


def wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class Rec:
    def __init__(self, delay=0.0, block_pulses=None):
        self.items = []
        self.lock = threading.Lock()
        self.delay = delay
        self.block_pulses = block_pulses

    def __call__(self, script):
        env = json.loads(script[len('window.__APP__.receive('):-1])
        if env['name'] == 'audio.pulse' and self.block_pulses is not None:
            self.block_pulses.wait(5)
        if self.delay:
            time.sleep(self.delay)
        with self.lock:
            self.items.append((time.monotonic(), env['name'], env['payload']))

    def of(self, name):
        with self.lock:
            return [i for i in self.items if i[1] == name]


class PulseSlotTest(unittest.TestCase):
    def make(self, rec, **kw):
        kw.setdefault('first_delivery_delay', 0.0)
        hub = EventHub(rec, **kw)
        self.addCleanup(hub.stop)
        return hub

    def test_dropped_before_ready_and_not_in_snapshot(self):
        rec = Rec()
        hub = self.make(rec)
        for i in range(10):
            hub.emit('audio.pulse', pulse(i))
        time.sleep(0.2)
        self.assertEqual(rec.items, [])
        snap = hub.go_ready(None, SETTINGS)
        self.assertNotIn('audio', json.dumps(sorted(snap)))
        self.assertIsNone(hub.latest('audio.pulse'))
        time.sleep(0.1)
        self.assertEqual(rec.items, [])

    def test_latest_only_and_rate_capped(self):
        rec = Rec()
        hub = self.make(rec, pulse_hz=30)
        hub.go_ready(None, SETTINGS)
        t0 = time.monotonic()
        i = 0
        while time.monotonic() - t0 < 1.0:      # producer at ~200 Hz
            hub.emit('audio.pulse', pulse(i))
            i += 1
            time.sleep(0.005)
        last_seq = i - 1
        time.sleep(0.15)
        got = rec.of('audio.pulse')
        self.assertLessEqual(len(got), 33)       # <= 30 Hz (+ slack)
        self.assertGreaterEqual(len(got), 20)
        # Every pulse that was not delivered must have been overwritten (latest-only slot).
        # A fixed count (> 100) was CPU-load dependent and failed on a busy machine.
        self.assertGreaterEqual(hub.pulses_overwritten, i - len(got) - 1)
        self.assertGreater(i, len(got))
        self.assertEqual(got[-1][2]['seq'], last_seq)   # the newest one always wins
        seqs = [g[2]['seq'] for g in got]
        self.assertEqual(seqs, sorted(seqs))

    def test_slow_evaluate_never_backlogs(self):
        rec = Rec(delay=0.1)                    # 10 Hz renderer
        hub = self.make(rec, pulse_hz=30)
        hub.go_ready(None, SETTINGS)
        for i in range(300):
            hub.emit('audio.pulse', pulse(i))
            time.sleep(0.002)
        time.sleep(0.35)
        n = len(rec.of('audio.pulse'))
        time.sleep(0.4)
        self.assertLessEqual(len(rec.of('audio.pulse')) - n, 1)  # nothing left queued
        self.assertEqual(rec.of('audio.pulse')[-1][2]['seq'], 299)

    def test_pulses_never_delay_events(self):
        gate = threading.Event()
        rec = Rec(block_pulses=gate)             # pulse evaluation stuck
        hub = self.make(rec)
        hub.go_ready(None, SETTINGS)
        hub.emit('audio.pulse', pulse(0))
        time.sleep(0.05)
        for i in range(1, 50):
            hub.emit('audio.pulse', pulse(i))
        hub.emit('track.changed', {'track_id': 't'})
        self.assertTrue(wait_for(lambda: rec.of('track.changed'), 1.0))
        self.assertEqual(hub.pending(), [])
        gate.set()

    def test_reset_clears_slot(self):
        gate = threading.Event()
        rec = Rec(block_pulses=gate)
        hub = self.make(rec)
        hub.go_ready(None, SETTINGS)
        hub.emit('audio.pulse', pulse(0))       # in flight (blocked)
        time.sleep(0.05)
        hub.emit('audio.pulse', pulse(1))       # waiting in slot
        hub.reset()
        gate.set()
        time.sleep(0.2)
        self.assertEqual([p[2]['seq'] for p in rec.of('audio.pulse')], [0])
        hub.emit('audio.pulse', pulse(2))       # not ready -> dropped
        time.sleep(0.1)
        self.assertEqual(len(rec.of('audio.pulse')), 1)


FG = {'fullscreen': True, 'visible': True, 'iconic': False, 'foreground': True, 'locked': False}


class StopOnCloseTest(unittest.TestCase):
    def test_stop_drops_everything_and_never_evaluates_again(self):
        gate = threading.Event()
        rec = Rec(block_pulses=gate)
        hub = EventHub(rec, first_delivery_delay=0.0)
        hub.go_ready(None, SETTINGS)
        hub.emit('audio.pulse', pulse(0))           # in flight, blocked
        time.sleep(0.05)
        for i in range(1, 20):
            hub.emit('audio.pulse', pulse(i))
            hub.emit('playback.state', {'i': i})
        hub.stop()                                   # window closing
        self.assertEqual(hub.pending(), [])
        n = len(rec.items)
        gate.set()
        time.sleep(0.2)
        for i in range(20):
            hub.emit('audio.pulse', pulse(100 + i))
            hub.emit('track.changed', {'track_id': 'late'})
        time.sleep(0.3)
        names_after = [x[1] for x in rec.items[n:]]
        self.assertLessEqual(len(names_after), 1)   # at most the one already in flight
        self.assertNotIn('track.changed', names_after)


class AudioGateTest(unittest.TestCase):
    def test_decide(self):
        self.assertTrue(decide(FG, False)[0])
        self.assertFalse(decide(dict(FG, fullscreen=False), True)[0])
        # SEC-19: no start unless the window is in the foreground ...
        self.assertFalse(decide(dict(FG, foreground=False), False)[0])
        # ... but a running capture is not paused just because focus moved
        self.assertTrue(decide(dict(FG, foreground=False), True)[0])
        # SEC-16: pause when minimised / hidden / locked
        for k, v in (('iconic', True), ('visible', False), ('locked', True)):
            self.assertFalse(decide(dict(FG, **{k: v}), True)[0], k)
            self.assertFalse(decide(dict(FG, **{k: v}), False)[0], k)

    def test_apply_pause_resume(self):
        made = []

        class P:
            def __init__(self, emit): made.append(self)
            def start(self): pass
            def stop(self): pass
        ac = AudioController(lambda n, p: None, P)
        self.assertFalse(ac.apply(dict(FG, foreground=False)))     # page entered fullscreen in background
        self.assertFalse(ac.running)
        self.assertTrue(ac.apply(FG))
        self.assertTrue(ac.running)
        self.assertFalse(ac.apply(dict(FG, iconic=True)))           # minimised -> paused
        self.assertFalse(ac.running)
        self.assertFalse(ac.apply(dict(FG, locked=True)))
        self.assertTrue(ac.apply(FG))                                # visible + foreground again
        self.assertTrue(ac.running)
        ac.apply(dict(FG, fullscreen=False))
        self.assertFalse(ac.running)
        self.assertEqual((ac.starts, ac.stops), (2, 2))


class AudioControllerTest(unittest.TestCase):
    def test_missing_backend_emits_once(self):
        events = []

        def factory(emit):
            raise ImportError('backend.audio missing')
        ac = AudioController(lambda n, p: events.append((n, p)), factory)
        ac.start(); ac.stop(); ac.start()
        self.assertEqual([e[0] for e in events], ['app.error'])
        self.assertEqual(events[0][1]['code'], 'AUDIO_UNAVAILABLE')
        self.assertTrue(events[0][1]['recoverable'])
        self.assertFalse(ac.running)

    def test_start_stop_idempotent(self):
        made = []

        class P:
            def __init__(self, emit): self.s = []; made.append(self)
            def start(self): self.s.append('start')
            def stop(self): self.s.append('stop')
        ac = AudioController(lambda n, p: None, P)
        ac.start(); ac.start()
        self.assertTrue(ac.running)
        ac.stop(); ac.stop()
        self.assertFalse(ac.running)
        self.assertEqual(len(made), 1)
        self.assertEqual(made[0].s, ['start', 'stop'])

    def test_raising_stop_is_contained(self):
        class P:
            def __init__(self, emit): pass
            def start(self): pass
            def stop(self): raise RuntimeError('device gone')
        ac = AudioController(lambda n, p: None, P)
        ac.start()
        ac.stop()
        self.assertFalse(ac.running)


if __name__ == '__main__':
    unittest.main()
