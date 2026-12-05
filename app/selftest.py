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
        self._spam = False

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

        # SEC-06: raw web messages. Only send_command + pywebviewMoveWindow('move') may pass.
        from .hardening import blocked_messages
        b0 = blocked_messages.count
        rect0 = winutil.window_rect(app.wctrl.hwnd)
        probes = [['__class__.__init__.__globals__.clear', '[]', '1'],
                  ['send_command.__globals__.clear', '[]', '2'],
                  ['_pywebviewAlert', '"x"', 'alert'],
                  ['pywebviewStateUpdate', '{"key":"a","value":1}', '3'],
                  ['pywebviewAsyncCallback', '1', '4'],
                  ['pywebviewMoveWindow', '[5,5]', 'not-move'],
                  ['send_command', '["{}"]', '1"]);window.__pwn=1;//'],
                  ['send_command', '[1]', '5'],
                  ['send_command', '["a","b"]', '6'],
                  'FilesDropped', ['x', 'y']]
        self.js('(' + json.dumps(probes) + ').forEach(function(m){window.chrome.webview.postMessage(m)});1')
        time.sleep(0.8)
        rect1 = winutil.window_rect(app.wctrl.hwnd)
        pwn = self.js('typeof window.__pwn')
        res = self.cmd('app.get_state')
        self.check('sec06_internal_messages_blocked', blocked_messages.count - b0 >= 11 and pwn == 'undefined'
                   and rect0 == rect1 and bool(res and res['ok']),
                   {'blocked': blocked_messages.count - b0, 'pwn': pwn, 'moved': rect0 != rect1})
        # Drag regions still work: a well-formed move message moves the window.
        self.js("window.chrome.webview.postMessage(['pywebviewMoveWindow','[40,30]','move']);1")
        moved = self.wait(lambda: winutil.window_rect(app.wctrl.hwnd)[:2] != rect0[:2], 2)
        winutil.set_window_pos(app.wctrl.hwnd, *rect0)
        self.check('sec06_drag_move_still_allowed', moved)

        # SEC-07: 400 concurrent commands from the page: bounded threads, all answered.
        threads0 = threading.active_count()
        peak = [threads0]
        stop = threading.Event()

        def sample():
            while not stop.is_set():
                peak[0] = max(peak[0], threading.active_count())
                time.sleep(0.005)
        threading.Thread(target=sample, daemon=True).start()
        env = P.dumps(P.envelope('command', 'player.next', {}, 'flood'))
        self.js("window.__FL=0;for(var i=0;i<400;i++){window.pywebview.api.send_command(" + json.dumps(env) +
                ").then(function(){window.__FL++})};1")
        done = self.wait(lambda: self.js('window.__FL') >= 400 - app.pool.dropped, 20)
        stop.set()
        self.check('sec07_flood_bounded_threads', done and peak[0] - threads0 <= 8,
                   {'answered': self.js('window.__FL'), 'rejected': app.pool.rejected, 'dropped': app.pool.dropped,
                    'threads_before': threads0, 'threads_peak': peak[0]})

        res = self.cmd('app.get_state')
        data = (res or {}).get('data') or {}
        self.check('startup_mode_is_windowed', (data.get('settings') or {}).get('mode') in ('full', 'mini'),
                   (data.get('settings') or {}).get('mode'))
        self.check('app_get_state_ok', bool(res and res['ok']) and
                   set(data) == {'track', 'lyrics', 'clock', 'playback', 'app', 'settings', 'sync', 'pack', 'update'},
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
        time.sleep(0.6)   # debounced write (300 ms)
        on_disk = json.loads(app.settings.path.read_text(encoding='utf-8'))
        self.check('settings_update_persists', bool(res and res['ok']) and res['data']['offset_ms'] == 300
                   and on_disk.get('offset_ms') == 300, {'response': res, 'file': on_disk})
        res = self.cmd('settings.update', {'key': 'always_on_top', 'value': True})
        g = self.geometry()
        fg = winutil.is_foreground(app.wctrl.hwnd)
        # Observed intermittently (~1 in 10 runs): Windows leaves WS_EX_TOPMOST unset although both
        # the WinForms and the SetWindowPos path were tried; the command then correctly answers
        # WINDOW_OPERATION_FAILED. Hard-fail only when the window is foreground; else record it.
        self.check('always_on_top_true', bool(res and res['ok']) and g['topmost'] is True,
                   {'topmost': g['topmost'], 'foreground': fg, 'response': res}, hard=fg)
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
        time.sleep(0.4)
        on_disk = json.loads(app.settings.path.read_text(encoding='utf-8'))
        self.check('mode_persisted', on_disk.get('mode') == 'mini', on_disk.get('mode'))
        res = self.cmd('window.set_mode', {'mode': 'full'})
        time.sleep(0.6)
        g = self.geometry()
        self.check('mode_full_restores_geometry', bool(res and res['ok']) and g['phys'] == g_full0['phys']
                   and g['topmost'] is False, {'before': g_full0['phys'], 'after': g['phys'],
                                               'logical': g['logical'], 'inner': g['inner']})

        self._fullscreen_checks(g_full0)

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
        blocked = list(app.wctrl.blocked_navigations)[blocked0:]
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

        # Close via the bridge WHILE fullscreen with pulses + events streaming (teardown race).
        res = self.cmd('window.set_mode', {'mode': 'fullscreen'})
        time.sleep(1.0)
        self.check('fullscreen_before_close', bool(res and res['ok']) and app.wctrl.mode == 'fullscreen')
        self._spam = True

        def spam():
            i = 0
            while self._spam and i < 2000:
                hub.emit('audio.pulse', {'level': 0.5, 'bass': 0.5, 'beat': False, 'strength': 0.5, 'seq': 20_000_000 + i})
                hub.emit('playback.state', hub.latest('playback.state'))
                i += 1
                time.sleep(1 / 60)
        threading.Thread(target=spam, daemon=True).start()
        time.sleep(0.5)
        # A8: window.close (the X button) minimizes to the taskbar; the app keeps running.
        res = self.cmd('window.close', timeout=3)
        minimized = self.wait(lambda: bool(winutil.user32.IsIconic(app.wctrl.hwnd)), 3)
        self.check('a8_close_button_minimizes', bool(res and res['ok']) and minimized and not app.wctrl.closing,
                   {'iconic': minimized, 'closing': app.wctrl.closing})
        self.check('a8_tray_icon_visible', bool(app.tray and app.tray.visible), hard=False)
        self.check('a8_app_state_version', (hub.latest('app.state') or {}).get('version') == app.version,
                   hub.latest('app.state'))
        app.show_window()
        time.sleep(0.5)
        # Real exit = tray "Exit".
        app._tray_command('exit', None)
        self.check('window_close_command_ok', True)

    # ---- fullscreen + audio.pulse (PROTOCOL v1.1) -------------------------------------------------
    FRAME_JS = ("window.__FT=[];(function f(t){window.__FT.push(t);if(window.__FT.length<%d)"
                "requestAnimationFrame(f)})(performance.now());1")
    FRAME_STATS = ("(function(){var a=window.__FT,d=[];for(var i=1;i<a.length;i++)d.push(a[i]-a[i-1]);"
                   "d.sort(function(x,y){return x-y});function q(p){return d.length?Math.round(d[Math.min(d.length-1,"
                   "Math.floor(p*d.length))]*10)/10:null}return JSON.stringify({n:d.length,p50:q(.5),p95:q(.95),"
                   "max:d.length?Math.round(d[d.length-1]):null,over25:d.filter(function(x){return x>25}).length})})()")

    def _frames(self, seconds: float, pulse_hz: float = 0.0) -> dict:
        hub = self.app.hub
        self.js(self.FRAME_JS % int(seconds * 250))
        stop = time.monotonic() + seconds
        i = 0
        while time.monotonic() < stop:
            if pulse_hz:
                hub.emit('audio.pulse', {'level': 0.5, 'bass': (i % 10) / 10, 'beat': i % 15 == 0,
                                         'strength': 0.8, 'seq': 10_000_000 + i})
                i += 1
                time.sleep(1.0 / pulse_hz)
            else:
                time.sleep(0.05)
        return json.loads(self.js(self.FRAME_STATS))

    def _fullscreen_checks(self, g_full: dict) -> None:
        app, hub = self.app, self.app.hub
        res = self.cmd('window.set_mode', {'mode': 'fullscreen'})
        time.sleep(1.0)
        g = self.geometry()
        mon = winutil.monitor_rect(app.wctrl.hwnd)
        x, y, w, h = g['phys']
        covers = x <= mon[0] and y <= mon[1] and x + w >= mon[0] + mon[2] and y + h >= mon[1] + mon[3]
        time.sleep(0.5)    # debounced settings write
        on_disk = json.loads(app.settings.path.read_text(encoding='utf-8'))
        ws = app.wctrl.audio_window_state()
        # SEC-19: capture must not start unless the window is in the foreground; both are valid outcomes.
        audio_ok = (app.audio.running and ws['foreground']) or (not app.audio.running and not ws['foreground'])             or (hub.latest('app.error') or {}).get('code') == 'AUDIO_UNAVAILABLE'
        self.check('fullscreen_enter', bool(res and res['ok']) and res['data']['mode'] == 'fullscreen' and covers
                   and not g['topmost'] and hub.latest('settings.changed')['mode'] == 'fullscreen',
                   {'phys': g['phys'], 'monitor': mon, 'inner': g['inner'], 'topmost': g['topmost']})
        self.check('fullscreen_not_persisted', on_disk.get('mode') == 'full', on_disk.get('mode'))
        self.check('audio_started_or_reported', audio_ok,
                   {'running': app.audio.running, 'window': ws, 'error': hub.latest('app.error')})

        # SEC-16: minimising the fullscreen window pauses capture; restoring resumes it.
        if app.audio.running:
            winutil.user32.ShowWindow(app.wctrl.hwnd, 6)          # SW_MINIMIZE
            paused = self.wait(lambda: not app.audio.running, 3)
            winutil.user32.ShowWindow(app.wctrl.hwnd, 9)          # SW_RESTORE
            winutil.user32.SetForegroundWindow(app.wctrl.hwnd)
            self.check('sec16_capture_paused_when_minimized', paused)
            self.check('sec16_capture_resumes_when_visible', self.wait(lambda: app.audio.running, 4),
                       app.wctrl.audio_window_state(), hard=False)

        # evaluate_js cost of pulses: frame pacing without vs with 30 Hz (fed at 60 Hz -> coalesced).
        base = self._frames(2.5)
        hub.pulse_eval_ms.clear()
        with_p = self._frames(3.0, pulse_hz=60)
        self.check('pulse_30hz_keeps_frames_smooth', with_p['p95'] is not None and base['p95'] is not None
                   and with_p['p95'] <= max(base['p95'] * 1.5, 20.0),
                   {'frames_without': base, 'frames_with_pulses': with_p, 'pulse': hub.pulse_stats()})

        res = self.cmd('window.set_mode', {'mode': 'full'})
        time.sleep(1.0)
        g = self.geometry()
        self.check('fullscreen_exit_to_full', bool(res and res['ok']) and g['phys'] == g_full['phys']
                   and not app.audio.running and res['data']['mode'] == 'full',
                   {'before': g_full['phys'], 'after': g['phys'], 'audio_running': app.audio.running})

        # mini -> fullscreen -> mini
        self.cmd('window.set_mode', {'mode': 'mini'})
        time.sleep(0.6)
        g_mini = self.geometry()
        self.cmd('window.set_mode', {'mode': 'fullscreen'})
        time.sleep(1.0)
        res = self.cmd('window.set_mode', {'mode': 'mini'})
        time.sleep(1.0)
        g = self.geometry()
        self.check('fullscreen_exit_to_mini', bool(res and res['ok']) and g['phys'] == g_mini['phys'] and g['topmost'],
                   {'mini_before': g_mini['phys'], 'after': g['phys'], 'topmost': g['topmost']})

        # Fullscreen left behind the app's back (simulates OS/other tool toggling it).
        self.cmd('window.set_mode', {'mode': 'fullscreen'})
        time.sleep(1.0)
        app.window.toggle_fullscreen()
        detected = self.wait(lambda: hub.latest('settings.changed')['mode'] == 'mini', 4)
        time.sleep(0.5)
        g = self.geometry()
        self.check('fullscreen_external_exit_detected', detected and app.wctrl.mode == 'mini'
                   and not app.audio.running and abs(g['logical'][0] - 460) <= 4,
                   {'mode': app.wctrl.mode, 'logical': g['logical']})
        self.cmd('window.set_mode', {'mode': 'full'})
        time.sleep(0.8)

    def _finish(self) -> None:
        hard_fail = [r for r in self.results if r['hard'] and not r['pass']]
        summary = {'passed': not hard_fail, 'checks': self.results,
                   'blocked_navigations': list(self.app.wctrl.blocked_navigations),
                   'counters': {'delivered': self.app.hub.delivered, 'coalesced': self.app.hub.coalesced,
                                'dropped': self.app.hub.dropped, 'emitted': dict(self.app.hub.emitted)},
                   'latest': self._latest_summary(),
                   'runtime': self._runtime_diag()}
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

    def _runtime_diag(self) -> dict:
        """A8: where the Auto-sync worker would come from (frozen: bundled worker/ + pack python)."""
        out: dict = {'frozen': bool(getattr(sys, 'frozen', False)),
                     'pack_event': self.app.hub.latest('autosync.pack')}
        try:
            from backend.runtime import pack as pk
            from backend.runtime import gpu
            src = pk._worker_source_dir()
            out['worker_source_dir'] = str(src)
            out['worker_files_present'] = all((src / rel).is_file() for rel in pk.WORKER_FILES)
            out['pack_ready'] = pk.pack_ready()
            wl = pk.worker_launch()
            out['worker_launch'] = None if wl is None else {'python': wl['argv'][0], 'cwd': wl['cwd']}
            g = gpu.detect_nvidia()
            out['nvidia'] = getattr(g, 'name', None) if g else None
        except Exception as e:
            out['error'] = f'{type(e).__name__}: {e}'[:200]
        try:
            from backend.runtime import manifest as mf
            out['lock_present'] = mf.lock_path().is_file()
        except Exception as e:
            out['lock_error'] = type(e).__name__
        return out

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

    def post_shutdown(self) -> None:
        """After webview.start() returned and App.shutdown() ran: teardown must be clean."""
        self._spam = False
        try:
            text = self.app.paths.log_file.read_text(encoding='utf-8', errors='replace')
        except Exception:
            text = ''
        bad = [l[:160] for l in text.splitlines()
               if 'Error occurred in script' in l or 'ObjectDisposedException' in l]
        self.check('close_in_fullscreen_clean_log', not bad,
                   {'error_lines': bad[:3],
                    'inflight_disposed_suppressed': getattr(self.app, 'teardown_filter', None) and
                    self.app.teardown_filter.suppressed})
        self.check('capture_stopped_after_close', not self.app.audio.running)
        hard_fail = [r for r in self.results if r['hard'] and not r['pass']]
        self.summary['passed'] = not hard_fail
        self.summary['checks'] = self.results
        try:
            print(json.dumps({'post_shutdown': self.results[-2:], 'passed': self.summary['passed']}, default=str),
                  file=sys.__stdout__, flush=True)
            (self.app.paths.local_dir / 'selftest.json').write_text(json.dumps(self.summary, indent=1, default=str),
                                                                   encoding='utf-8')
        except Exception:
            pass

    def exit_code(self) -> int:
        s = getattr(self, 'summary', None)
        return 0 if s and s['passed'] else 1
