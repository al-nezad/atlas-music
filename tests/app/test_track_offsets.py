import json
import tempfile
import time
import unittest
from pathlib import Path

from app.bridge import Bridge
from app.delivery import EventHub
from app.settings import SettingsError, SettingsStore
from app.track_offsets import MAX_ENTRIES, OffsetTracker, TrackOffsets, track_key


def env(name, payload):
    return json.dumps({'protocol': '1.0', 'type': 'command', 'name': name, 'request_id': 'r',
                       'timestamp': 0, 'payload': payload})


def track(tid, dur=230000):
    return {'track_id': tid, 'title': 'T', 'artist': 'A', 'album': '', 'duration_ms': dur,
            'source_app': 'MSEdge', 'artwork': None}


def lyrics(tid, lrclib_id):
    return {'track_id': tid, 'status': 'line_synced', 'source': 'lrclib',
            'match': {'lrclib_id': lrclib_id, 'artist': 'A', 'title': 'T', 'score': 0.95} if lrclib_id else None,
            'lines': []}


class RangeTest(unittest.TestCase):
    def test_offset_range_is_60s(self):
        with tempfile.TemporaryDirectory() as d:
            s = SettingsStore(Path(d) / 's.json', debounce=0)
            self.assertEqual(s.update('offset_ms', 26000)['offset_ms'], 26000)
            self.assertEqual(s.update('offset_ms', -60000)['offset_ms'], -60000)
            for bad in (60001, -60001, True, "1"):
                with self.assertRaises(SettingsError):
                    s.update('offset_ms', bad)
            hub = EventHub(autostart=False)
            b = Bridge(hub, s, lambda: None, None)
            ok = json.loads(b.handle(env('settings.update', {'key': 'offset_ms', 'value': 26000})))['payload']
            self.assertTrue(ok['ok'])
            bad = json.loads(b.handle(env('settings.update', {'key': 'offset_ms', 'value': 60001})))['payload']
            self.assertEqual(bad['error'], 'INVALID_ARGUMENT')
            hub.stop()


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'track_offsets.json'

    def test_key(self):
        self.assertEqual(track_key(7725680, 230000), 'lrclib:7725680:d115')
        self.assertEqual(track_key(7725680, 230900), 'lrclib:7725680:d115')   # same 2 s bucket
        self.assertNotEqual(track_key(7725680, 236000), track_key(7725680, 230000))  # other upload/cut
        self.assertEqual(track_key(5, None), 'lrclib:5:dna')
        for bad in (None, 0, -1, '5', True, 1.5):
            self.assertIsNone(track_key(bad, 1000))

    def test_persist_delete_bound_corrupt(self):
        s = TrackOffsets(self.path)
        self.assertTrue(s.set('lrclib:1:d10', 26000))
        self.assertFalse(s.set('lrclib:1:d10', 60001))
        self.assertFalse(s.set(None, 5))
        s2 = TrackOffsets(self.path)
        s2.load()
        self.assertEqual(s2.get('lrclib:1:d10'), 26000)
        s2.set('lrclib:1:d10', 0)                       # 0 deletes
        s3 = TrackOffsets(self.path)
        s3.load()
        self.assertEqual(len(s3), 0)
        for i in range(MAX_ENTRIES + 5):
            s3._data[f'lrclib:{i + 1}:d1'] = 100
        s3.set('lrclib:999999:d1', 200)
        self.assertLessEqual(len(s3), MAX_ENTRIES)
        self.path.write_text('{broken', encoding='utf-8')
        s4 = TrackOffsets(self.path)
        s4.load()
        self.assertEqual(len(s4), 0)
        self.assertTrue(self.path.with_name('track_offsets.json.bad').exists())
        self.path.write_text(json.dumps({'lrclib:1:d1': 'x', 'evil': 5, 'lrclib:2:d1': 99999, 'lrclib:3:d1': -500}))
        s5 = TrackOffsets(self.path)
        s5.load()
        self.assertEqual(dict(s5._data), {'lrclib:3:d1': -500})


class TrackerFlowTest(unittest.TestCase):
    """Through the real EventHub observer + Bridge, as the App wires it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = SettingsStore(Path(self.tmp.name) / 'settings.json', debounce=0)
        self.hub = EventHub(autostart=False)
        self.addCleanup(self.hub.stop)
        self.store = TrackOffsets(Path(self.tmp.name) / 'track_offsets.json')

        def apply(v):
            if self.settings.get('offset_ms') != v:
                self.settings.update('offset_ms', v)
                self.hub.emit('settings.changed', self.settings.snapshot())
        self.tracker = OffsetTracker(self.store, apply)
        self.hub.observer = self.tracker.on_event
        self.bridge = Bridge(self.hub, self.settings, lambda: None, None)
        self.bridge.on_setting_changed = lambda k, v: self.tracker.on_user_offset(v) if k == 'offset_ms' else None

    def user_offset(self, v):
        res = json.loads(self.bridge.handle(env('settings.update', {'key': 'offset_ms', 'value': v})))
        self.assertTrue(res['payload']['ok'])

    def offset(self):
        return self.settings.get('offset_ms')

    def test_intro_video_remembered_and_new_track_resets(self):
        self.hub.emit('track.changed', track('t1', 260000))
        self.hub.emit('lyrics.loaded', lyrics('t1', 111))
        self.user_offset(26000)                               # 26 s intro
        self.assertEqual(self.store.get(track_key(111, 260000)), 26000)
        self.hub.emit('track.changed', track('t2', 200000))   # next song
        self.assertEqual(self.offset(), 0)
        self.assertEqual(self.hub.latest('settings.changed')['offset_ms'], 0)
        self.hub.emit('lyrics.loaded', lyrics('t2', 222))
        self.assertEqual(self.offset(), 0)
        self.hub.emit('track.changed', track('t3', 260500))   # same video again (new track instance)
        self.assertEqual(self.offset(), 0)                    # unknown until lyrics identify it
        self.hub.emit('lyrics.loaded', lyrics('t3', 111))
        self.assertEqual(self.offset(), 26000)
        self.assertEqual(self.hub.latest('settings.changed')['offset_ms'], 26000)

    def test_no_lrclib_id_not_persisted(self):
        self.hub.emit('track.changed', track('t1'))
        self.hub.emit('lyrics.loaded', lyrics('t1', None))
        self.user_offset(5000)
        self.assertEqual(len(self.store), 0)
        self.hub.emit('track.changed', track('t2'))
        self.assertEqual(self.offset(), 0)

    def test_stale_lyrics_ignored_and_same_track_update_keeps_offset(self):
        self.hub.emit('track.changed', track('t1'))
        self.hub.emit('lyrics.loaded', lyrics('t1', 1))
        self.user_offset(3000)
        self.hub.emit('track.changed', track('t1'))          # same track_id re-emitted (metadata refresh)
        self.assertEqual(self.offset(), 3000)
        self.hub.emit('lyrics.loaded', lyrics('old', 2))     # stale
        self.assertEqual(self.offset(), 3000)
        self.user_offset(0)
        self.assertEqual(self.store.get(track_key(1, 230000)), 0)

    def test_observer_failure_never_breaks_delivery(self):
        self.hub.observer = lambda n, p: 1 / 0
        self.hub.emit('track.changed', track('x'))
        self.assertEqual(self.hub.latest('track.changed')['track_id'], 'x')


if __name__ == '__main__':
    unittest.main()
