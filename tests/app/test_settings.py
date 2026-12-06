import json
import os
import tempfile
import unittest
from pathlib import Path

from app.paths import resolve_paths
from app.settings import DEFAULTS, SettingsError, SettingsStore


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'sub' / 'settings.json'

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_defaults(self):
        s = SettingsStore(self.path)
        self.assertEqual(s.load(), DEFAULTS)
        self.assertFalse(self.path.exists())

    def test_save_load_round_trip(self):
        s = SettingsStore(self.path)
        s.load()
        s.update('offset_ms', 250)
        s.update('mode', 'mini')
        s.update('always_on_top', True)
        s.flush()
        s2 = SettingsStore(self.path)
        self.assertEqual(s2.load(), {'offset_ms': 250, 'mode': 'mini', 'always_on_top': True, 'auto_sync': True, 'power_profile': 'balanced', 'start_with_windows': False, 'check_updates': True})
        leftovers = [p.name for p in self.path.parent.iterdir() if p.name != 'settings.json']
        self.assertEqual(leftovers, [])   # no temp files left behind

    def test_validation(self):
        s = SettingsStore(self.path)
        for key, value in [('offset_ms', 60001), ('offset_ms', -60001), ('offset_ms', True), ('offset_ms', '1'),
                           ('mode', 'big'), ('mode', 1), ('always_on_top', 1), ('always_on_top', 'true'),
                           ('nope', 1), ('__class__', 1)]:
            with self.assertRaises(SettingsError, msg=(key, value)):
                s.update(key, value)
        self.assertEqual(s.snapshot(), DEFAULTS)
        self.assertEqual(s.update('offset_ms', 60000)['offset_ms'], 60000)
        self.assertEqual(s.update('offset_ms', -60000)['offset_ms'], -60000)

    def test_corrupt_file_recovers_and_keeps_bad_copy(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"offset_ms": 12, oops', encoding='utf-8')
        s = SettingsStore(self.path)
        self.assertEqual(s.load(), DEFAULTS)
        bad = self.path.with_name('settings.json.bad')
        self.assertTrue(bad.exists())
        self.assertIn('oops', bad.read_text(encoding='utf-8'))
        s.update('offset_ms', 5)
        s.flush()
        self.assertEqual(json.loads(self.path.read_text())['offset_ms'], 5)

    def test_non_object_root_and_bad_values(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('[1,2]', encoding='utf-8')
        self.assertEqual(SettingsStore(self.path).load(), DEFAULTS)
        self.path.write_text(json.dumps({'offset_ms': 99999, 'mode': 'mini', 'always_on_top': 'yes', 'x': 1}))
        self.assertEqual(SettingsStore(self.path).load(), {'offset_ms': 0, 'mode': 'mini', 'always_on_top': False, 'auto_sync': True, 'power_profile': 'balanced', 'start_with_windows': False, 'check_updates': True})

    def test_oversize_file_rejected(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(' ' * (70 * 1024) + '{}')
        self.assertEqual(SettingsStore(self.path).load(), DEFAULTS)

    def test_binary_garbage(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(os.urandom(512) + b'\xff\xfe')
        self.assertEqual(SettingsStore(self.path).load(), DEFAULTS)

    def test_writes_are_debounced_and_flushed(self):
        s = SettingsStore(self.path, debounce=0.2)
        for v in range(-1000, 1000, 50):
            s.update('offset_ms', v)
        self.assertEqual(s.writes, 0)
        self.assertEqual(s.get('offset_ms'), 950)          # memory is immediate
        import time
        time.sleep(0.5)
        self.assertEqual(s.writes, 1)                      # one write per burst
        self.assertEqual(json.loads(self.path.read_text())['offset_ms'], 950)
        s.update('offset_ms', 7)
        s.flush()                                          # exit path: synchronous
        self.assertEqual(s.writes, 2)
        self.assertEqual(json.loads(self.path.read_text())['offset_ms'], 7)
        s.flush()
        self.assertEqual(s.writes, 2)                      # nothing dirty, no write

    def test_fullscreen_is_never_persisted(self):
        s = SettingsStore(self.path, debounce=0)
        s.update('mode', 'mini')
        with self.assertRaises(SettingsError):
            s.update('mode', 'fullscreen')
        s.set_runtime_mode('fullscreen')
        self.assertEqual(s.snapshot()['mode'], 'fullscreen')
        self.assertEqual(s.get('mode'), 'fullscreen')
        s.update('offset_ms', 10)                          # a write while fullscreen
        s.flush()
        self.assertEqual(json.loads(self.path.read_text())['mode'], 'mini')
        self.assertEqual(SettingsStore(self.path).load()['mode'], 'mini')
        with self.assertRaises(SettingsError):
            s.set_runtime_mode('mini')
        s.set_runtime_mode(None)
        self.assertEqual(s.snapshot()['mode'], 'mini')

    def test_auto_sync_default_and_persist(self):
        s = SettingsStore(self.path, debounce=0)
        self.assertIs(s.load()['auto_sync'], True)
        s.update('auto_sync', False)
        self.assertIs(SettingsStore(self.path).load()['auto_sync'], False)
        for bad in [0, 'no', None]:
            with self.assertRaises(SettingsError):
                s.update('auto_sync', bad)
        self.path.write_text(json.dumps({'auto_sync': 'off'}))
        self.assertIs(SettingsStore(self.path).load()['auto_sync'], True)   # invalid -> default

    def test_save_failure_reported_once(self):
        self.path.mkdir(parents=True)          # settings.json is a directory -> os.replace fails
        calls = []
        s = SettingsStore(self.path, debounce=0)
        s.on_save_error = lambda: calls.append(1)
        s.update('offset_ms', 1)
        s.update('offset_ms', 2)
        self.assertEqual(s.save_failures, 2)
        self.assertEqual(calls, [1])           # one app.error per failure streak
        self.assertEqual(s.get('offset_ms'), 2)   # memory still updated
        leftovers = [p.name for p in self.path.parent.iterdir() if p.name.endswith('.tmp')]
        self.assertEqual(leftovers, [])

    def test_paths_override_and_defaults(self):
        p = resolve_paths({'ATLASMUSIC_DATA_DIR': self.tmp.name})
        self.assertTrue(str(p.settings_file).startswith(str(Path(self.tmp.name).resolve())))
        p = resolve_paths({'APPDATA': r'C:\R', 'LOCALAPPDATA': r'C:\L'})
        self.assertEqual(p.settings_file, Path(r'C:\R\AtlasMusic\settings.json'))
        self.assertEqual(p.log_file, Path(r'C:\L\AtlasMusic\atlasmusic.log'))


if __name__ == '__main__':
    unittest.main()
