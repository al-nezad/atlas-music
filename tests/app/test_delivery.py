import json
import threading
import time
import unittest

from app.delivery import EventHub
from app.window import is_allowed_navigation, origin_of

SETTINGS = {'offset_ms': 0, 'mode': 'full', 'always_on_top': False, 'auto_sync': True}


class Recorder:
    def __init__(self, block: threading.Event | None = None):
        self.scripts = []
        self.block = block
        self.lock = threading.Lock()

    def __call__(self, script):
        if self.block is not None:
            self.block.wait(5)
        with self.lock:
            self.scripts.append(script)

    def names(self):
        with self.lock:
            return [json.loads(s[len('window.__APP__.receive('):-1])['name'] for s in self.scripts]


def wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class DeliveryTest(unittest.TestCase):
    def make(self, rec, **kw):
        kw.setdefault('first_delivery_delay', 0.0)
        hub = EventHub(rec, **kw)
        self.addCleanup(hub.stop)
        return hub

    def test_not_delivered_before_ready(self):
        rec = Recorder()
        hub = self.make(rec)
        hub.emit('track.changed', {'track_id': 't1'})
        hub.emit('clock.sync', {'track_id': 't1', 'seq': 1})
        time.sleep(0.2)
        self.assertEqual(rec.scripts, [])
        self.assertEqual(hub.pending(), [])
        snap = hub.go_ready(None, SETTINGS)
        self.assertEqual(snap['track'], {'track_id': 't1'})
        self.assertEqual(snap['clock']['seq'], 1)
        time.sleep(0.1)
        self.assertEqual(rec.scripts, [])  # snapshot carried them; nothing replayed
        hub.emit('playback.state', {'status': 'playing'})
        self.assertTrue(wait_for(lambda: rec.names() == ['playback.state']))

    def test_sync_auto_latest_before_ready_then_live(self):
        rec = Recorder()
        hub = self.make(rec)
        hub.emit('sync.auto', {'track_id': 't', 'offset_ms': 100, 'state': 'measuring'})
        hub.emit('sync.auto', {'track_id': 't', 'offset_ms': 180, 'state': 'locked'})
        time.sleep(0.1)
        self.assertEqual(rec.scripts, [])
        snap = hub.go_ready(None, SETTINGS)
        self.assertEqual(snap['sync']['offset_ms'], 180)
        hub.emit('sync.auto', {'track_id': 't', 'offset_ms': 220, 'state': 'locked'})
        self.assertTrue(wait_for(lambda: rec.names() == ['sync.auto']))
        self.assertIsNone(self.make(Recorder()).go_ready(None, SETTINGS)['sync'])   # default null
        # backend snapshot key is honoured when nothing was emitted yet
        self.assertEqual(self.make(Recorder()).go_ready({'sync': {'offset_ms': 5}}, SETTINGS)['sync'],
                         {'offset_ms': 5})

    def test_snapshot_defaults(self):
        hub = self.make(Recorder())
        snap = hub.go_ready({'track': None, 'app': None, 'bogus': 1}, SETTINGS)
        self.assertEqual(snap['app'], {'status': 'starting', 'message': None})
        self.assertNotIn('bogus', snap)
        self.assertEqual(snap['settings'], SETTINGS)
        self.assertIsNone(snap['lyrics'])

    def test_first_delivery_held_briefly(self):
        rec = Recorder()
        hub = self.make(rec, first_delivery_delay=0.3)
        hub.go_ready(None, SETTINGS)
        hub.emit('track.changed', {'track_id': 't'})
        time.sleep(0.1)
        self.assertEqual(rec.scripts, [])
        self.assertTrue(wait_for(lambda: len(rec.scripts) == 1, 1.0))

    def test_coalescing_keeps_latest_clock_after_track(self):
        gate = threading.Event()
        rec = Recorder(block=gate)
        hub = self.make(rec)
        hub.go_ready(None, SETTINGS)
        hub.emit('app.state', {'status': 'ready', 'message': None})   # sender blocks on this one
        time.sleep(0.1)
        for i in range(50):
            hub.emit('clock.sync', {'track_id': 't1', 'seq': i})
        hub.emit('track.changed', {'track_id': 't2'})
        hub.emit('clock.sync', {'track_id': 't2', 'seq': 100})
        self.assertEqual(hub.pending(), ['track.changed', 'clock.sync'])
        self.assertGreaterEqual(hub.coalesced, 50)
        gate.set()
        self.assertTrue(wait_for(lambda: len(rec.scripts) == 3))
        self.assertEqual(rec.names(), ['app.state', 'track.changed', 'clock.sync'])
        last = json.loads(rec.scripts[-1][len('window.__APP__.receive('):-1])
        self.assertEqual(last['payload']['seq'], 100)

    def test_queue_bounded(self):
        gate = threading.Event()
        hub = self.make(Recorder(block=gate), max_queue=10)
        hub.go_ready(None, SETTINGS)
        for i in range(100):
            hub.emit('playback.state', {'i': i})
        self.assertLessEqual(len(hub.pending()), 10)
        self.assertGreater(hub.dropped, 0)
        gate.set()

    def test_reset_on_reload(self):
        gate = threading.Event()
        rec = Recorder(block=gate)
        hub = self.make(rec)
        hub.go_ready(None, SETTINGS)
        hub.emit('app.state', {'status': 'ready', 'message': None})   # in flight
        time.sleep(0.05)
        hub.emit('track.changed', {'track_id': 'old'})                # queued
        hub.reset()                                                    # new document
        self.assertFalse(hub.ready)
        self.assertEqual(hub.pending(), [])
        hub.emit('track.changed', {'track_id': 'during-reload'})
        self.assertEqual(hub.pending(), [])
        gate.set()
        time.sleep(0.2)
        self.assertEqual(rec.names(), ['app.state'])
        snap = hub.go_ready(None, SETTINGS)
        self.assertEqual(snap['track']['track_id'], 'during-reload')
        hub.emit('clock.sync', {'seq': 1})
        self.assertTrue(wait_for(lambda: rec.names() == ['app.state', 'clock.sync']))

    def test_evaluate_errors_do_not_kill_sender(self):
        calls = []

        def flaky(script):
            calls.append(script)
            if len(calls) == 1:
                raise RuntimeError('page navigating')
        hub = self.make(flaky)
        hub.go_ready(None, SETTINGS)
        hub.emit('app.state', {'status': 'ready', 'message': None})
        hub.emit('playback.state', {'status': 'paused'})
        self.assertTrue(wait_for(lambda: len(calls) == 2))
        self.assertEqual(hub.delivered, 1)

    def test_hung_evaluate_replaced(self):
        hang = threading.Event()
        rec = []

        def ev(script):
            if not rec:
                rec.append('hung')
                hang.wait(5)
                return
            rec.append(script)
        hub = self.make(ev, eval_timeout=0.2)
        hub.go_ready(None, SETTINGS)
        hub.emit('app.state', {'status': 'ready', 'message': None})
        time.sleep(0.4)
        hub.emit('playback.state', {'status': 'paused'})
        self.assertTrue(wait_for(lambda: len(rec) == 2))
        hang.set()

    def test_unknown_and_unserializable_dropped(self):
        rec = Recorder()
        hub = self.make(rec)
        hub.go_ready(None, SETTINGS)
        hub.emit('evil.event', {})
        hub.emit('track.changed', {'x': object()})
        hub.emit('track.changed', {'x': float('nan')})
        time.sleep(0.1)
        self.assertEqual(rec.scripts, [])
        self.assertIsNone(hub.latest('track.changed'))

    def test_payload_frozen(self):
        hub = self.make(Recorder())
        p = {'track_id': 'a'}
        hub.emit('track.changed', p)
        p['track_id'] = 'mutated'
        self.assertEqual(hub.latest('track.changed'), {'track_id': 'a'})

    def test_null_track_payload(self):
        hub = self.make(Recorder())
        hub.emit('track.changed', {'track_id': 'a'})
        hub.emit('track.changed', None)
        self.assertIsNone(hub.go_ready({'track': {'track_id': 'stale'}}, SETTINGS)['track'])


class NavigationPolicyTest(unittest.TestCase):
    def test_origin_match(self):
        app = origin_of('http://127.0.0.1:51234/index.html')
        self.assertEqual(app, ('http', '127.0.0.1', 51234))
        ok = ['http://127.0.0.1:51234/', 'http://127.0.0.1:51234/index.html?x=1#y']
        bad = ['https://127.0.0.1:51234/', 'http://127.0.0.1:51235/', 'http://localhost:51234/',
               'http://127.0.0.1.evil.com:51234/', 'http://evil.com/?http://127.0.0.1:51234/',
               'http://127.0.0.1:51234@evil.com/', 'file:///C:/Windows/win.ini', 'mailto:a@b.c',
               'ms-settings:', 'javascript:alert(1)', 'data:text/html,x', 'about:blank', '', None,
               'https://example.com/']
        for u in ok:
            self.assertTrue(is_allowed_navigation(u, app), u)
        for u in bad:
            self.assertFalse(is_allowed_navigation(u, app), u)
        self.assertFalse(is_allowed_navigation('http://127.0.0.1:51234/', None))


if __name__ == '__main__':
    unittest.main()
