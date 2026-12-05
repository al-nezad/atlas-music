import json
import tempfile
import threading
import unittest
from pathlib import Path

from app import protocol as P
from app.bridge import Bridge
from app.delivery import EventHub
from app.settings import SettingsStore


_UNSET = object()


def env(name, payload=_UNSET, rid='req-1', **over):
    e = {'protocol': '1.0', 'type': 'command', 'name': name, 'request_id': rid,
         'timestamp': 1796430000000, 'payload': {} if payload is _UNSET else payload}
    e.update(over)
    return json.dumps(e)


class FakeService:
    def __init__(self):
        self.calls = []
        self.result = {'ok': True, 'error': None, 'data': {}}

    def command(self, name, payload):
        self.calls.append((name, payload))
        if name == 'app.get_state':
            return {'ok': True, 'error': None, 'data': {'track': {'track_id': 't1', 'title': 'T'},
                                                        'app': {'status': 'ready', 'message': None}}}
        return self.result


class FakeWindow:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def set_mode(self, mode):
        self.calls.append(('mode', mode)); return self.ok

    def set_on_top(self, v):
        self.calls.append(('top', v)); return self.ok

    def minimize(self):
        self.calls.append(('min',)); return self.ok

    def request_close(self):
        self.calls.append(('close',))


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = SettingsStore(Path(self.tmp.name) / 'settings.json')
        self.hub = EventHub(autostart=False)
        self.svc = FakeService()
        self.win = FakeWindow()
        self.bridge = Bridge(self.hub, self.settings, lambda: self.svc, self.win)

    def tearDown(self):
        self.hub.stop()
        self.tmp.cleanup()

    def call(self, raw):
        out = self.bridge.handle(raw)
        self.assertIsInstance(out, str)
        out.encode('ascii')  # ensure_ascii
        res = json.loads(out)
        self.assertEqual(res['protocol'], '1.0')
        self.assertEqual(res['type'], 'response')
        return res

    def assertErr(self, raw, code='INVALID_ARGUMENT'):
        res = self.call(raw)
        self.assertEqual(res['payload'], {'ok': False, 'error': code, 'data': None}, raw[:200] if isinstance(raw, str) else raw)
        return res

    # ---- envelope ---------------------------------------------------------------------------
    def test_bad_json_and_types(self):
        for raw in ['{not json', '', '[]', '"x"', 'null', '1', 'NaN', '{"a": NaN}', None, 42, b'{}', {'a': 1}]:
            res = self.assertErr(raw)
            self.assertIsNone(res['request_id'])

    def test_deep_nesting_does_not_crash(self):
        self.assertErr('[' * 30000 + ']' * 30000)
        self.assertErr(env('player.seek', {'position_ms': 1}).replace('{"position_ms": 1}', '{"position_ms": ' + '[' * 20000 + ']' * 20000 + '}'))

    def test_oversize_rejected(self):
        big = env('lyrics.retry', {'track_id': 'x' * (P.MAX_MESSAGE_BYTES + 10)})
        self.assertErr(big)
        # multi-byte chars count in bytes
        big2 = env('lyrics.retry', {'track_id': '\u00e9' * (P.MAX_MESSAGE_BYTES // 2 + 10)})
        self.assertGreater(len(big2.encode('utf-8')), P.MAX_MESSAGE_BYTES)
        self.assertErr(big2)

    def test_envelope_fields(self):
        self.assertErr(env('app.get_state', protocol='2.0'))
        self.assertErr(env('app.get_state', protocol=1.0))
        self.assertErr(env('app.get_state', type='event'))
        self.assertErr(env('app.get_state', payload=[]))
        self.assertErr(env('app.get_state', payload=None))
        self.assertErr(env('app.get_state', timestamp='now'))
        self.assertErr(env('app.get_state', timestamp=True))
        self.assertErr(env('app.get_state', extra=1))
        self.assertErr(env('x' * 65))
        self.assertErr(env(123))
        res = self.assertErr(env('app.get_state', rid='r' * 65))
        self.assertIsNone(res['request_id'])
        self.assertErr(env('app.get_state', rid=5))
        e = json.loads(env('app.get_state')); del e['payload']
        self.assertErr(json.dumps(e))

    def test_unknown_command(self):
        res = self.assertErr(env('player.explode'), 'UNKNOWN_COMMAND')
        self.assertEqual(res['request_id'], 'req-1')
        self.assertErr(env('__class__'), 'UNKNOWN_COMMAND')
        self.assertErr(env('open_url', {'url': 'https://evil'}), 'UNKNOWN_COMMAND')

    def test_request_id_echoed(self):
        res = self.call(env('player.next', rid='abc-123'))
        self.assertEqual(res['request_id'], 'abc-123')
        self.assertEqual(res['name'], 'player.next')
        self.assertTrue(res['payload']['ok'])

    # ---- payloads ---------------------------------------------------------------------------
    def test_empty_payload_commands_strict(self):
        for name in ['app.get_state', 'player.toggle_play_pause', 'player.next', 'player.previous',
                     'window.minimize', 'window.close']:
            self.assertErr(env(name, {'x': 1}))

    def test_seek(self):
        self.assertTrue(self.call(env('player.seek', {'position_ms': 45000}))['payload']['ok'])
        self.assertEqual(self.svc.calls[-1], ('player.seek', {'position_ms': 45000}))
        for bad in [-1, '100', True, None, 10 ** 12, [1], {'a': 1}, 1234.6, 1234.0]:
            self.assertErr(env('player.seek', {'position_ms': bad}))
        self.assertErr(env('player.seek', {}))
        self.assertErr(env('player.seek', {'position_ms': 1, 'x': 2}))
        self.assertErr('{"protocol":"1.0","type":"command","name":"player.seek","request_id":"r","payload":{"position_ms":Infinity}}')

    def test_retry(self):
        self.assertTrue(self.call(env('lyrics.retry', {'track_id': 't-1'}))['payload']['ok'])
        for bad in ['', 5, None, 'x' * 300]:
            self.assertErr(env('lyrics.retry', {'track_id': bad}))

    def test_backend_errors_normalized(self):
        self.svc.result = {'ok': False, 'error': 'SESSION_NOT_FOUND', 'data': None}
        self.assertEqual(self.call(env('player.next'))['payload']['error'], 'SESSION_NOT_FOUND')
        self.svc.result = {'ok': False, 'error': 'Traceback: secret path', 'data': None}
        self.assertEqual(self.call(env('player.next'))['payload']['error'], 'INTERNAL_ERROR')
        self.svc.result = 'garbage'
        self.assertEqual(self.call(env('player.next'))['payload']['error'], 'INTERNAL_ERROR')

        def boom(name, payload):
            raise RuntimeError('C:\\Users\\secret')
        self.svc.command = boom
        res = self.call(env('player.next'))
        self.assertEqual(res['payload']['error'], 'INTERNAL_ERROR')
        self.assertNotIn('secret', json.dumps(res))

    def test_no_backend(self):
        b = Bridge(self.hub, self.settings, lambda: None, self.win)
        res = json.loads(b.handle(env('player.next')))
        self.assertEqual(res['payload']['error'], 'NOT_SUPPORTED')
        res = json.loads(b.handle(env('app.get_state')))
        self.assertTrue(res['payload']['ok'])
        self.assertEqual(res['payload']['data']['app'], {'status': 'starting', 'message': None})

    def test_settings_update(self):
        res = self.call(env('settings.update', {'key': 'offset_ms', 'value': -300}))
        self.assertEqual(res['payload']['data'], {'offset_ms': -300, 'mode': 'full', 'always_on_top': False, 'auto_sync': True, 'power_profile': 'balanced', 'start_with_windows': False, 'check_updates': True})
        self.assertEqual(self.hub.latest('settings.changed')['offset_ms'], -300)
        self.settings.flush()
        self.assertEqual(json.loads(self.settings.path.read_text())['offset_ms'], -300)
        for bad in [60001, -60001, '5', True, None, 100.5, float('nan')]:
            raw = env('settings.update', {'key': 'offset_ms', 'value': bad}) if bad == bad else \
                '{"protocol":"1.0","type":"command","name":"settings.update","request_id":"r","payload":{"key":"offset_ms","value":NaN}}'
            self.assertErr(raw)
        self.assertErr(env('settings.update', {'key': 'mode', 'value': 'mini'}))
        self.assertErr(env('settings.update', {'key': '__class__', 'value': 1}))
        self.assertErr(env('settings.update', {'key': 'always_on_top', 'value': 1}))
        self.assertErr(env('window.set_always_on_top', {'value': True}), 'UNKNOWN_COMMAND')
        res = self.call(env('settings.update', {'key': 'always_on_top', 'value': True}))
        self.assertTrue(res['payload']['data']['always_on_top'])
        self.assertEqual(self.win.calls[-1], ('top', True))

    def test_auto_sync_setting(self):
        seen = []
        self.bridge.on_setting_changed = lambda k, v: seen.append((k, v))
        res = self.call(env('settings.update', {'key': 'auto_sync', 'value': False}))
        self.assertTrue(res['payload']['ok'])
        self.assertIs(res['payload']['data']['auto_sync'], False)
        self.assertIs(self.hub.latest('settings.changed')['auto_sync'], False)
        self.assertEqual(seen, [('auto_sync', False)])
        self.settings.flush()
        self.assertIs(json.loads(self.settings.path.read_text())['auto_sync'], False)
        for bad in [0, 1, 'false', None, [True]]:
            self.assertErr(env('settings.update', {'key': 'auto_sync', 'value': bad}))
        self.assertEqual(seen, [('auto_sync', False)])           # hook not called for invalid input
        self.bridge.on_setting_changed = lambda k, v: 1 / 0      # a failing hook never breaks the command
        self.assertTrue(self.call(env('settings.update', {'key': 'auto_sync', 'value': True}))['payload']['ok'])

    def test_sync_in_snapshot(self):
        self.hub.emit('sync.auto', {'track_id': 't1', 'offset_ms': 180, 'confidence': 0.7, 'lines': 8,
                                    'state': 'locked'})
        data = self.call(env('app.get_state'))['payload']['data']
        self.assertEqual(data['sync']['offset_ms'], 180)

    def test_window_commands(self):
        res = self.call(env('window.set_mode', {'mode': 'mini'}))
        self.assertEqual(res['payload']['data']['mode'], 'mini')
        self.assertEqual(self.settings.get('mode'), 'mini')
        self.assertErr(env('window.set_mode', {'mode': 'huge'}))
        self.assertErr(env('window.set_mode', {'mode': ['mini']}))
        self.assertTrue(self.call(env('window.minimize'))['payload']['ok'])
        self.assertTrue(self.call(env('window.close'))['payload']['ok'])
        self.assertIn(('close',), self.win.calls)
        self.win.ok = False
        self.assertErr(env('window.set_mode', {'mode': 'full'}), 'WINDOW_OPERATION_FAILED')
        self.assertEqual(self.settings.get('mode'), 'mini')  # not persisted when the op failed

    def test_fullscreen_mode(self):
        self.call(env('window.set_mode', {'mode': 'mini'}))
        res = self.call(env('window.set_mode', {'mode': 'fullscreen'}))
        self.assertTrue(res['payload']['ok'])
        self.assertEqual(res['payload']['data']['mode'], 'fullscreen')
        self.assertEqual(self.hub.latest('settings.changed')['mode'], 'fullscreen')
        self.assertEqual(self.win.calls[-1], ('mode', 'fullscreen'))
        self.settings.flush()
        self.assertEqual(json.loads(self.settings.path.read_text())['mode'], 'mini')   # never persisted
        snap = self.call(env('app.get_state'))['payload']['data']['settings']
        self.assertEqual(snap['mode'], 'fullscreen')
        res = self.call(env('window.set_mode', {'mode': 'full'}))
        self.assertEqual(res['payload']['data']['mode'], 'full')
        self.settings.flush()
        self.assertEqual(json.loads(self.settings.path.read_text())['mode'], 'full')
        for bad in ['FULLSCREEN', 'fullscreen ', 'maximized', None, True]:
            self.assertErr(env('window.set_mode', {'mode': bad}))
        self.assertErr(env('settings.update', {'key': 'mode', 'value': 'fullscreen'}))

    def test_fullscreen_left_externally(self):
        self.call(env('window.set_mode', {'mode': 'fullscreen'}))
        self.bridge.mode_changed_externally('full')
        self.assertEqual(self.hub.latest('settings.changed')['mode'], 'full')
        self.assertEqual(self.settings.snapshot()['mode'], 'full')

    def test_failed_fullscreen_not_recorded(self):
        self.win.ok = False
        self.assertErr(env('window.set_mode', {'mode': 'fullscreen'}), 'WINDOW_OPERATION_FAILED')
        self.assertEqual(self.settings.snapshot()['mode'], 'full')

    def test_injection_strings_round_trip(self):
        evil = '</script><img src=x onerror=alert(1)>\u2028\u2029"\'\\${x}`\x00'
        res = self.call(env('lyrics.retry', {'track_id': evil}, rid='r"</script>'))
        self.assertEqual(res['request_id'], 'r"</script>')
        self.assertEqual(self.svc.calls[-1][1]['track_id'], evil)
        # event path: the script is a single call with an ASCII-only JSON literal
        self.hub.go_ready(None, self.settings.snapshot())
        self.hub.emit('track.changed', {'track_id': 't', 'title': evil})
        (gen, name, script), = list(self.hub._queue)
        self.assertTrue(script.startswith('window.__APP__.receive({') and script.endswith('})'))
        script.encode('ascii')
        for raw_char in ['\u2028', '\u2029', '\x00', '\n']:
            self.assertNotIn(raw_char, script)   # escaped by ensure_ascii / JSON
        payload = json.loads(script[len('window.__APP__.receive('):-1])
        self.assertEqual(payload['payload']['title'], evil)

    def test_js_function(self):
        fn = self.bridge.js_function()
        self.assertEqual(fn.__name__, 'send_command')
        self.assertTrue(json.loads(fn(env('player.next')))['payload']['ok'])
        self.assertEqual(json.loads(fn())['payload']['error'], 'INVALID_ARGUMENT')
        self.assertEqual(json.loads(fn('a', 'b'))['payload']['error'], 'INVALID_ARGUMENT')

    def test_get_state_snapshot(self):
        self.hub.emit('track.changed', {'track_id': 't2', 'title': 'Newer'})
        self.hub.emit('clock.sync', {'track_id': 't2', 'seq': 3})
        res = self.call(env('app.get_state'))
        data = res['payload']['data']
        self.assertEqual(set(data), {'track', 'lyrics', 'clock', 'playback', 'app', 'settings', 'sync', 'pack', 'update'})
        self.assertEqual(data['track']['track_id'], 't2')      # emitted latest wins over backend snapshot
        self.assertEqual(data['clock']['seq'], 3)
        self.assertEqual(data['app'], {'status': 'ready', 'message': None})
        self.assertEqual(data['settings'], self.settings.snapshot())
        self.assertTrue(self.hub.ready)

    def test_concurrent_calls(self):
        errors = []

        def worker(i):
            for j in range(50):
                res = json.loads(self.bridge.handle(env('player.next', rid=f'{i}-{j}')))
                if res['request_id'] != f'{i}-{j}' or not res['payload']['ok']:
                    errors.append(res)
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
