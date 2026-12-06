"""A8: settings additions, release-page command, update check, tray menu model, startup shortcut spec,
close-to-minimize policy, app.state version."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path

from app import protocol as P
from app import startup, tray, updater
from app.bridge import Bridge
from app.delivery import EventHub
from app.settings import SettingsError, SettingsStore


def env(name, payload=None, rid='r1'):
    return json.dumps({'protocol': '1.0', 'type': 'command', 'name': name, 'request_id': rid,
                       'timestamp': 0, 'payload': {} if payload is None else payload})


class SettingsA8Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = SettingsStore(Path(self.tmp.name) / 'settings.json', debounce=0)

    def test_defaults(self):
        d = self.s.load()
        self.assertEqual((d['power_profile'], d['start_with_windows'], d['check_updates']), ('balanced', False, True))

    def test_validation_and_persist(self):
        self.s.update('power_profile', 'battery')
        self.s.update('start_with_windows', True)
        self.s.update('check_updates', False)
        d = SettingsStore(self.s.path).load()
        self.assertEqual((d['power_profile'], d['start_with_windows'], d['check_updates']), ('battery', True, False))
        for k, v in [('power_profile', 'turbo'), ('power_profile', 1), ('power_profile', 'Battery'),
                     ('start_with_windows', 1), ('check_updates', 'yes')]:
            with self.assertRaises(SettingsError):
                self.s.update(k, v)

    def test_bridge_settings_update(self):
        hub = EventHub(autostart=False)
        self.addCleanup(hub.stop)
        b = Bridge(hub, self.s, lambda: None, None)
        seen = []
        b.on_setting_changed = lambda k, v: seen.append((k, v))
        for k, v in [('power_profile', 'performance'), ('start_with_windows', True), ('check_updates', False)]:
            res = json.loads(b.handle(env('settings.update', {'key': k, 'value': v})))
            self.assertTrue(res['payload']['ok'], k)
            self.assertEqual(res['payload']['data'][k], v)
            self.assertEqual(hub.latest('settings.changed')[k], v)
        self.assertEqual([k for k, _ in seen], ['power_profile', 'start_with_windows', 'check_updates'])
        for k, v in [('power_profile', 'max'), ('start_with_windows', 'true'), ('check_updates', None)]:
            res = json.loads(b.handle(env('settings.update', {'key': k, 'value': v})))
            self.assertEqual(res['payload']['error'], 'INVALID_ARGUMENT')


class ReleasePageCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = EventHub(autostart=False)
        self.addCleanup(self.hub.stop)
        self.b = Bridge(self.hub, SettingsStore(Path(self.tmp.name) / 's.json'), lambda: None, None)

    def call(self, payload=None):
        return json.loads(self.b.handle(env('app.open_release_page', payload)))['payload']

    def test_not_wired_or_no_update(self):
        self.assertEqual(self.call()['error'], 'NOT_SUPPORTED')
        self.b.open_release_page = lambda: False
        self.assertEqual(self.call()['error'], 'NOT_SUPPORTED')
        self.b.open_release_page = lambda: True
        self.assertTrue(self.call()['ok'])

    def test_page_cannot_supply_url(self):
        self.b.open_release_page = lambda: True
        self.assertEqual(self.call({'url': 'https://evil.example'})['error'], 'INVALID_ARGUMENT')

    def test_app_opens_only_updater_url(self):
        from app.main import App
        opened = []
        fake = type('A', (), {})()
        fake.updater = updater.Updater('1.0.0', fetch=lambda: {
            'tag_name': 'v1.2.0', 'html_url': 'https://github.com/al-nezad/atlas-music/releases/tag/v1.2.0'},
            thread=False)
        fake._opener = opened.append
        self.assertFalse(App.open_release_page(fake))           # no check yet
        fake.updater.check()
        self.assertTrue(App.open_release_page(fake))
        self.assertEqual(opened, ['https://github.com/al-nezad/atlas-music/releases/tag/v1.2.0'])
        # a hostile html_url from the API is replaced by the fixed releases page
        fake.updater = updater.Updater('1.0.0', fetch=lambda: {
            'tag_name': 'v9', 'html_url': 'https://evil.example/al-nezad/atlas-music/releases'}, thread=False)
        fake.updater.check()
        self.assertTrue(App.open_release_page(fake))
        self.assertEqual(opened[-1], updater.RELEASES_PAGE)


class UpdaterTest(unittest.TestCase):
    def test_versions(self):
        self.assertTrue(updater.is_newer('v1.0.1', '1.0.0'))
        self.assertTrue(updater.is_newer('1.1', '1.0.9'))
        self.assertFalse(updater.is_newer('v1.0.0', '1.0.0'))
        self.assertFalse(updater.is_newer('1.0', '1.0.0'))
        self.assertFalse(updater.is_newer('garbage', '1.0.0'))

    def test_release_url_validation(self):
        ok = ['https://github.com/al-nezad/atlas-music/releases',
              'https://github.com/al-nezad/atlas-music/releases/tag/v1.2.0']
        bad = ['http://github.com/al-nezad/atlas-music/releases', 'https://github.com.evil/al-nezad/atlas-music/releases',
               'https://user@github.com/al-nezad/atlas-music/releases', 'https://github.com:443/al-nezad/atlas-music/releases',
               'https://github.com/al-nezad/atlas-music/releasesX', 'https://github.com/al-nezad/other/releases',
               'https://github.com/al-nezad/atlas-music/releases/../../x', 'https://github.com/al-nezad/atlas-music/releases?a=1',
               'https://github.com/al-nezad/atlas-music/releases#x', 'https://github.com/al-nezad/atlas-music/releases/%2e%2e',
               'file:///C:/x', 'javascript:alert(1)', '', None, 5]
        for u in ok:
            self.assertTrue(updater.is_release_url(u), u)
        for u in bad:
            self.assertFalse(updater.is_release_url(u), u)

    def test_available_none_and_quiet_failures(self):
        events = []
        u = updater.Updater('1.0.0', on_change=events.append, thread=False,
                            fetch=lambda: {'tag_name': 'v1.1.0', 'html_url': updater.RELEASES_PAGE + '/tag/v1.1.0'})
        u.check()
        self.assertEqual(u.payload()['latest'], '1.1.0')
        self.assertEqual(events[-1]['state'], 'available')
        u = updater.Updater('1.1.0', thread=False, fetch=lambda: {'tag_name': 'v1.1.0'})
        u.check()
        self.assertIsNone(u.payload())
        self.assertEqual(u.snapshot()['state'], 'none')

        def http404():
            raise urllib.error.HTTPError(updater.API_LATEST, 404, 'Not Found', {}, None)
        for fetch in (http404, lambda: (_ for _ in ()).throw(OSError('offline')), lambda: {'tag_name': ''},
                      lambda: {}):
            u = updater.Updater('1.0.0', thread=False, fetch=fetch)
            u.check()
            self.assertEqual(u.snapshot()['state'], 'unavailable')
            self.assertIsNone(u.payload())

    def test_one_check_at_a_time(self):
        gate = threading.Event()
        u = updater.Updater('1.0.0', fetch=lambda: (gate.wait(2), {'tag_name': 'v1.0.0'})[1])
        self.assertTrue(u.check())
        self.assertFalse(u.check())
        gate.set()
        end = time.monotonic() + 2
        while u.snapshot()['state'] == 'checking' and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(u.snapshot()['state'], 'none')


class TrayMenuTest(unittest.TestCase):
    def test_menu_model(self):
        items = tray.build_menu_items({'auto_sync': True, 'power_profile': 'battery', 'start_with_windows': False,
                                       'update_latest': None})
        labels = [i[1] for i in items]
        self.assertEqual(labels, ['Show Atlas Music', '', 'Auto-sync', 'Power profile', 'Start with Windows',
                                  'Check for updates', '', 'Exit'])
        self.assertTrue(items[2][2] & tray.MF_CHECKED)
        self.assertFalse(items[4][2] & tray.MF_CHECKED)
        power = items[3][3]
        self.assertEqual([c[1] for c in power], ['Performance', 'Balanced', 'Battery'])
        self.assertEqual([bool(c[2] & tray.MF_CHECKED) for c in power], [False, False, True])
        items = tray.build_menu_items({'update_latest': '1.2.0'})
        self.assertIn('Update available - v1.2.0', [i[1] for i in items])

    def test_commands(self):
        st = {'auto_sync': True, 'start_with_windows': False, 'update_latest': None}
        self.assertEqual(tray.command_for(tray.ID_SHOW, st), ('show', None))
        self.assertEqual(tray.command_for(tray.ID_AUTOSYNC, st), ('auto_sync', False))
        self.assertEqual(tray.command_for(tray.ID_STARTUP, st), ('start_with_windows', True))
        self.assertEqual(tray.command_for(tray.ID_UPDATES, st), ('check_updates', None))
        self.assertEqual(tray.command_for(tray.ID_UPDATES, dict(st, update_latest='2')), ('open_update', None))
        self.assertEqual(tray.command_for(12, st), ('power_profile', 'battery'))
        self.assertEqual(tray.command_for(tray.ID_EXIT, st), ('exit', None))
        self.assertIsNone(tray.command_for(0, st))       # menu dismissed

    def test_real_tray_icon_lifecycle(self):
        from app.paths import ICON_FILE
        got = []
        t = tray.Tray(str(ICON_FILE), lambda: {}, lambda n, v: got.append(n), uid=77)
        try:
            self.assertTrue(t.start())
            self.assertTrue(t.visible)
        finally:
            t.stop()
        self.assertFalse(t.visible)


class StartupSpecTest(unittest.TestCase):
    def test_frozen_and_source(self):
        tgt, arg, wd = startup.shortcut_spec(frozen=True, executable=r'C:\Apps\AtlasMusic\AtlasMusic.exe')
        self.assertEqual((tgt, arg, wd), (r'C:\Apps\AtlasMusic\AtlasMusic.exe', '', r'C:\Apps\AtlasMusic'))
        tgt, arg, wd = startup.shortcut_spec(entry=r'C:\src\run.py', frozen=False, executable=r'C:\venv\python.exe')
        self.assertTrue(tgt.lower().endswith('.exe'))
        self.assertEqual(arg, '"C:\\src\\run.py"')
        self.assertEqual(wd, r'C:\src')

    def test_startup_dir_follows_redirected_appdata(self):
        d = startup.startup_dir({'APPDATA': r'C:\Temp\fakeroaming'}, known=lambda n: r'C:\Users\x\AppData\Roaming')
        self.assertEqual(d, r'C:\Temp\fakeroaming\Microsoft\Windows\Start Menu\Programs\Startup')
        d = startup.startup_dir({'APPDATA': r'C:\Users\x\AppData\Roaming'},
                                known=lambda n: r'C:\Users\x\AppData\Roaming' if n == 'roaming' else r'D:\Startup')
        self.assertEqual(d, r'D:\Startup')

    def test_create_and_remove_real_shortcut(self):
        with tempfile.TemporaryDirectory() as tmp:
            lnk = os.path.join(tmp, 'Atlas Music.lnk')
            ok, err = startup.apply(True, lnk=lnk, frozen=True, executable=r'C:\Apps\AtlasMusic\AtlasMusic.exe')
            self.assertTrue(ok, err)
            self.assertTrue(startup.is_enabled(lnk))
            ok, err = startup.apply(False, lnk=lnk)
            self.assertTrue(ok, err)
            self.assertFalse(os.path.exists(lnk))


class ClosePolicyAndVersionTest(unittest.TestCase):
    def test_close_minimizes_unless_exiting(self):
        from app.window import WindowController
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        hub = EventHub(autostart=False)
        self.addCleanup(hub.stop)
        w = WindowController(SettingsStore(Path(tmp.name) / 's.json'), hub)
        self.addCleanup(w.shutdown)
        exiting = {'v': False}
        w.allow_close = lambda: exiting['v']
        self.assertIs(w._on_closing(None), False)     # cancelled -> minimized
        self.assertFalse(w.closing)
        exiting['v'] = True
        self.assertIsNone(w._on_closing(None))
        self.assertTrue(w.closing)

    def test_app_state_carries_version(self):
        rec = []
        hub = EventHub(rec.append, first_delivery_delay=0)
        self.addCleanup(hub.stop)
        hub.app_version = '1.0.0'
        snap = hub.go_ready(None, {})
        self.assertEqual(snap['app']['version'], '1.0.0')
        hub.emit('app.state', {'status': 'ready', 'message': None})
        self.assertEqual(hub.latest('app.state')['version'], '1.0.0')
        end = time.monotonic() + 2
        while not rec and time.monotonic() < end:
            time.sleep(0.01)
        self.assertIn('"version":"1.0.0"', rec[0])

    def test_pack_and_update_routing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        hub = EventHub(autostart=False)
        self.addCleanup(hub.stop)
        calls = []
        svc = type('S', (), {'command': lambda self, n, p: (calls.append(n), {'ok': True, 'error': None, 'data': {}})[1]})()
        b = Bridge(hub, SettingsStore(Path(tmp.name) / 's.json'), lambda: svc, None)
        for n in ('autosync.pack_install', 'autosync.pack_cancel', 'autosync.pack_remove'):
            self.assertTrue(json.loads(b.handle(env(n)))['payload']['ok'])
            self.assertEqual(json.loads(b.handle(env(n, {'x': 1})))['payload']['error'], 'INVALID_ARGUMENT')
        self.assertEqual(calls, ['autosync.pack_install', 'autosync.pack_cancel', 'autosync.pack_remove'])
        hub.emit('autosync.pack', {'state': 'absent', 'progress': 0})
        hub.emit('app.update', {'latest': '1.1.0', 'url': updater.RELEASES_PAGE})
        data = json.loads(b.handle(env('app.get_state')))['payload']['data']
        self.assertEqual(data['pack']['state'], 'absent')
        self.assertEqual(data['update']['latest'], '1.1.0')


if __name__ == '__main__':
    unittest.main()
