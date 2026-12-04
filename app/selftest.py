"""STARLYRICS_SELFTEST=1: drive the real window through evaluate_js and record evidence, then close.

Results: printed as JSON on stdout and written to <data dir>/local/selftest.json. Exit code 0 only if
every hard check passed. Uses a temp data dir (never the user's settings) unless STARLYRICS_DATA_DIR is set.
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
from typing import Any

from . import protocol as P
from . import winutil

log = logging.getLogger('starlyrics.selftest')

INJECTION = 'Inj </script><b id="pwn">x</b> \u2028 "\' \\ ${1} <img src=x onerror=alert(1)>'


class SelfTest:
    def __init__(self, app):
        self.app = app
        self.results: list[dict] = []
        self.ready_count = 0
        self._ready_evt = threading.Event()
        app.bridge.on_ready = self._on_ready
        self._req = 0

    def _on_ready(self) -> None:
        self.ready_count += 1
        self._ready_evt.set()

    # ---- helpers -------------------------------------------------------------------------------
    def check(self, name: str, passed: bool, detail: Any = None, hard: bool = True) -> bool:
        self.results.append({'check': name, 'pass': bool(passed), 'hard': hard, 'detail': detail})
        log.info('SELFTEST %s %s %s', 'PASS' if passed else ('FAIL' if hard else 'WARN'), name, detail)
        return passed

    def js(self, script: str) -> Any:
        return self.app.window.evaluate_js(script)

    def cmd(self, name: str, payload: dict | None = None, timeout: float = 5.0) -> dict | None:
        self._req += 1
        env = P.envelope('command', name, payload if payload is not None else {}, f'st-{self._req}')
        key = f'__ST_{self._req}'
        self.js(f'window.{key}=null;window.pywebview.api.send_command({json.dumps(P.dumps(env))})'
                f'.then(function(r){{window.{key}=r;}});1')
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            raw = self.js(f'window.{key}')
            if raw:
                res = json.loads(raw)
                if res.get('request_id') != env['request_id']:
                    return {'_bad_request_id': res.get('request_id')}
                return res['payload']
            time.sleep(0.05)
        return None

    def poke(self, n: int = 3) -> None:
        """Re-emit the latest playback.state (idempotent for JS) so flow checks don't depend on the
        service's own cadence (the real backend may only heartbeat every 2 s)."""
        p = self.app.hub.latest('playback.state')
        for _ in range(n):
            self.app.hub.emit('playback.state', p)
            time.sleep(0.05)

    @staticmethod
    def wait(pred, timeout: float, step: float = 0.1) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if pred():
                    return True
            except Exception:
                pass
            time.sleep(step)
        return False

    def geometry(self) -> dict:
        hwnd = self.app.wctrl.hwnd
        x, y, w, h = winutil.window_rect(hwnd)
        scale = winutil.dpi_scale(hwnd)
        inner = self.js('[window.innerWidth, window.innerHeight]')
        return {'phys': [x, y, w, h], 'scale': scale, 'logical': [round(w / scale), round(h / scale)],
                'inner': inner, 'topmost': winutil.is_topmost(hwnd), 'work_area': winutil.work_area(hwnd)}

    # ---- the run -------------------------------------------------------------------------------
    def run(self) -> None:
        try:
            self._run()
        except Exception as e:
            log.exception('selftest crashed')
            self.check('selftest_completed', False, f'{type(e).__name__}: {e}')
        finally:
            self._finish()

    def _run(self) -> None:
        app = self.app
        hub = app.hub
        self.check('ready_signal_received', self._ready_evt.wait(20), {'ready_count': self.ready_count})
        time.sleep(0.8)   # let the shown-handler geometry op finish
        self.start_mode = app.wctrl.mode
        self.start_geometry = self.geometry()
        self.check('webview2_core_initialized', app.wctrl.core_ready.wait(5) and not app.wctrl.core_failed)
        self.check('dwm_rounded_corners', app.wctrl.rounded_corners, hard=False)
        origin = self.js('location.origin')
        self.check('page_loaded_from_local_server', isinstance(origin, str) and origin.startswith('http://127.0.0.1:'),
                   origin)

        keys = self.js('JSON.stringify(Object.keys(window.pywebview.api))')
        self.check('js_api_exposes_only_send_command', keys == '["send_command"]', keys)

        # Raw dispatch probes for non-exposed / dunder paths (pywebview walks getattr on js_api).
        before = len(app.settings.snapshot())
        self.js("['__class__.__init__.__globals__.clear','send_command.__globals__.clear','_bridge.handle',"
                "'js_function','shutdown'].forEach(function(n,i){try{window.pywebview._jsApiCallback(n,[],'probe'+i)}"
                "catch(e){}});1")
        time.sleep(0.5)
        res = self.cmd('app.get_state')
        self.check('private_dispatch_probes_harmless', bool(res and res['ok']) and len(app.settings.snapshot()) == before)

        res = self.cmd('app.get_state')
        data = (res or {}).get('data') or {}
        self.check('app_get_state_ok', bool(res and res['ok']) and
                   set(data) == {'track', 'lyrics', 'clock', 'playback', 'app', 'settings'},
                   {'keys': sorted(data), 'app': data.get('app'),
                    'track_title': (data.get('track') or {}).get('title')})

        d0 = hub.delivered
        self.poke()
        self.check('events_delivered_after_ready', self.wait(lambda: hub.delivered > d0 + 2, 5),
                   {'delivered': hub.delivered, 'coalesced': hub.coalesced, 'dropped': hub.dropped})
        ui_text = self.js("document.getElementById('ui') ? document.getElementById('ui').innerText : ''") or ''
        title = (app.service.track['title'] if app.fake and app.service else None)
        if title:
            self.check('ui_shows_track_title', title in ui_text, ui_text[:120], hard=False)

        # Bridge validation through the real JS path.
        bad = self.js("window.__BAD=null;window.pywebview.api.send_command('{not json').then(function(r){window.__BAD=r});1")
        self.wait(lambda: self.js('window.__BAD'), 3)
        bad = json.loads(self.js('window.__BAD') or '{}')
        self.check('bad_json_rejected', bad.get('payload', {}).get('error') == 'INVALID_ARGUMENT', bad.get('payload'))
        res = self.cmd('nope.unknown')
        self.check('unknown_command_rejected', bool(res) and res['error'] == 'UNKNOWN_COMMAND', res)
        res = self.cmd('settings.update', {'key': 'offset_ms', 'value': 99999})
        self.check('out_of_range_rejected', bool(res) and res['error'] == 'INVALID_ARGUMENT', res)

        # Injection-looking strings round-trip as text.
        if app.fake and app.service:
            tr = dict(app.service.track)
            tr['title'] = INJECTION
            hub.emit('track.changed', tr)
            time.sleep(1.0)
            pwn = self.js("document.getElementById('pwn') === null")
            shown = self.js(f"document.body.innerText.indexOf({json.dumps(INJECTION[:20])}) >= 0")
            self.check('injection_string_not_executed', pwn is True, {'rendered_as_text': shown})
            hub.emit('track.changed', app.service.track)

        # settings.update persists.
        res = self.cmd('settings.update', {'key': 'offset_ms', 'value': 300})
        on_disk = json.loads(app.settings.path.read_text(encoding='utf-8'))
        self.check('settings_update_persists', bool(res and res['ok']) and res['data']['offset_ms'] == 300
                   and on_disk.get('offset_ms') == 300, {'response': res, 'file': on_disk})
        res = self.cmd('settings.update', {'key': 'always_on_top', 'value': True})
        g = self.geometry()
        self.check('always_on_top_true', bool(res and res['ok']) and g['topmost'] is True, g['topmost'])
        res = self.cmd('settings.update', {'key': 'always_on_top', 'value': False})
        g = self.geometry()
        self.check('always_on_top_false', bool(res and res['ok']) and g['topmost'] is False, g['topmost'])

        # Modes.
        if self.start_mode == 'mini':
            g = self.start_geometry
            wa = g['work_area']
            x, y, w, h = g['phys']
            near_br = abs((wa[0] + wa[2]) - (x + w)) < 60 * g['scale'] and abs((wa[1] + wa[3]) - (y + h)) < 60 * g['scale']
            self.check('startup_in_persisted_mini_mode', abs(g['logical'][0] - 460) <= 4
                       and abs(g['logical'][1] - 260) <= 4 and g['topmost'] and near_br, g)
            res = self.cmd('window.set_mode', {'mode': 'full'})
            time.sleep(0.6)
            self.check('mini_start_then_full', bool(res and res['ok']), self.geometry())
        g_full0 = self.geometry()
        self.check('full_size', abs(g_full0['logical'][0] - 1100) <= 4 and abs(g_full0['logical'][1] - 700) <= 4,
                   {'logical': g_full0['logical'], 'inner': g_full0['inner']})
        res = self.cmd('window.set_mode', {'mode': 'mini'})
        time.sleep(0.6)
        g = self.geometry()
        wa = g['work_area']
        x, y, w, h = g['phys']
        near_br = abs((wa[0] + wa[2]) - (x + w)) < 60 * g['scale'] and abs((wa[1] + wa[3]) - (y + h)) < 60 * g['scale']
        self.check('mode_mini_resizes', bool(res and res['ok']) and abs(g['logical'][0] - 460) <= 4
                   and abs(g['logical'][1] - 260) <= 4 and g['topmost'] and near_br,
                   {'response_mode': ((res or {}).get('data') or {}).get('mode'), 'geometry': g})
        on_disk = json.loads(app.settings.path.read_text(encoding='utf-8'))
        self.check('mode_persisted', on_disk.get('mode') == 'mini', on_disk.get('mode'))
        res = self.cmd('window.set_mode', {'mode': 'full'})
        time.sleep(0.6)
        g = self.geometry()
        self.check('mode_full_restores_geometry', bool(res and res['ok']) and g['phys'] == g_full0['phys']
                   and g['topmost'] is False, {'before': g_full0['phys'], 'after': g['phys'],
                                               'logical': g['logical'], 'inner': g['inner']})

        # Minimize (worker thread -> pywebview Invoke) and recovery.
        res = self.cmd('window.minimize')
        iconic = self.wait(lambda: bool(winutil.user32.IsIconic(self.app.wctrl.hwnd)), 3)
        d0 = hub.delivered
        self.poke()
        flowing = self.wait(lambda: hub.delivered > d0 + 2, 4)
        self.check('window_minimize', bool(res and res['ok']) and iconic and flowing,
                   {'iconic': iconic, 'delivery_while_minimized': flowing})
        res = self.cmd('window.set_mode', {'mode': 'full'})
        time.sleep(0.6)
        self.check('set_mode_restores_from_minimized', bool(res and res['ok'])
                   and not winutil.user32.IsIconic(self.app.wctrl.hwnd), self.geometry()['logical'])

        # Navigation lock.
        ready_before = self.ready_count
        d0 = hub.delivered
        blocked0 = len(app.wctrl.blocked_navigations)
        self.js("location.href='https://example.com/'; 1")
        time.sleep(2.0)
        self.js("window.open('https://example.org/', '_blank'); 1")
        time.sleep(1.5)
        self.js("location.href='file:///C:/Windows/win.ini'; 1")
        time.sleep(1.5)
        origin_after = self.js('location.origin')
        blocked = app.wctrl.blocked_navigations[blocked0:]
        # file:// from an http page is refused by Chromium itself before NavigationStarting fires,
        # so only "still on the app origin" is required for it.
        self.check('external_navigation_blocked', origin_after == origin and 'https://example.com' in blocked
                   and 'https://example.org' in blocked,
                   {'origin_after': origin_after, 'blocked': blocked})
        self.poke()
        self.check('blocked_navigation_keeps_delivery', hub.ready and self.wait(lambda: hub.delivered > d0 + 2, 4)
                   and self.ready_count == ready_before, {'ready': hub.ready, 'delivered_delta': hub.delivered - d0})

        # Reload resets the ready signal; delivery resumes after the new app.get_state.
        loads0 = app.wctrl.content_loads
        rc0 = self.ready_count
        self._ready_evt.clear()
        self.js('setTimeout(function(){location.reload()}, 50); 1')
        reset_seen = self.wait(lambda: app.wctrl.content_loads > loads0, 8)
        again = self.wait(lambda: self.ready_count > rc0 and hub.ready, 15)
        d1 = hub.delivered
        time.sleep(0.4)
        self.poke()
        flowing = self.wait(lambda: hub.delivered > d1 + 1, 4)
        self.check('reload_resets_and_resumes', reset_seen and again and flowing,
                   {'content_loads': app.wctrl.content_loads, 'ready_count': self.ready_count})

        # Close via the bridge (clean shutdown path).
        res = self.cmd('window.close', timeout=3)
        self.check('window_close_command_ok', bool(res and res['ok']), res)

    def _finish(self) -> None:
        hard_fail = [r for r in self.results if r['hard'] and not r['pass']]
        summary = {'passed': not hard_fail, 'checks': self.results,
                   'blocked_navigations': self.app.wctrl.blocked_navigations,
                   'counters': {'delivered': self.app.hub.delivered, 'coalesced': self.app.hub.coalesced,
                                'dropped': self.app.hub.dropped, 'emitted': dict(self.app.hub.emitted)},
                   'latest': self._latest_summary()}
        self.summary = summary
        try:
            (self.app.paths.local_dir / 'selftest.json').write_text(json.dumps(summary, indent=1, default=str),
                                                                   encoding='utf-8')
        except Exception:
            pass
        try:
            sys.__stdout__ and print(json.dumps(summary, indent=1, default=str), file=sys.__stdout__, flush=True)
        except Exception:
            pass
        # Make sure the window goes away even if window.close failed.
        def ensure_closed():
            time.sleep(2.0)
            try:
                self.app.window.destroy()
            except Exception:
                pass
        threading.Thread(target=ensure_closed, daemon=True).start()

    def _latest_summary(self) -> dict:
        h = self.app.hub
        tr = h.latest('track.changed') or {}
        ly = h.latest('lyrics.loaded') or {}
        ck = h.latest('clock.sync') or {}
        return {'track': {k: tr.get(k) for k in ('title', 'artist', 'source_app', 'duration_ms')} if tr else None,
                'artwork': bool(tr.get('artwork')) if tr else None,
                'lyrics': {'status': ly.get('status'), 'lines': len(ly.get('lines') or []),
                           'match': ly.get('match')} if ly else None,
                'clock': {k: ck.get(k) for k in ('status', 'position_ms', 'seq', 'kind')} if ck else None,
                'playback': h.latest('playback.state'), 'app': h.latest('app.state'),
                'error': h.latest('app.error')}

    def exit_code(self) -> int:
        s = getattr(self, 'summary', None)
        return 0 if s and s['passed'] else 1
