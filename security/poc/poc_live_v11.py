"""v1.1 re-verification against a REAL running Atlas Music window (fake lyrics service, temp data dir,
private single-instance lock name so a running user/demo instance is neither blocked nor focused).

Re-checks SEC-06 (message allowlist), SEC-07 (bounded command pool), SEC-08 (replacement HTTP server),
and the v1.1 audio surface: loopback capture runs only while fullscreen, stops after leaving, pulses are
lossy and not in the app.get_state snapshot, nothing audio-related is written to disk or the log.
NOTE: briefly (~4 s) puts the window into OS fullscreen.
Run: .venv/Scripts/python.exe security/poc/poc_live_v11.py   -> security/poc/v1.1/poc_live_v11.out.json
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
PY = sys.executable
OUT = Path(__file__).parent / 'v1.1' / 'poc_live_v11.out.json'
OUT.parent.mkdir(exist_ok=True)

DATA = tempfile.mkdtemp(prefix='atlasmusic-secpoc11-')
os.environ['ATLASMUSIC_DATA_DIR'] = DATA
os.environ['ATLASMUSIC_FAKE_SERVICE'] = '1'
for k in ('ATLASMUSIC_SELFTEST', 'ATLASMUSIC_DEBUG', 'ATLASMUSIC_ALLOW_UNPATCHED'):
    os.environ.pop(k, None)

import webview  # noqa: E402
import app.main as appmain  # noqa: E402
from app import winutil  # noqa: E402

appmain.MUTEX_NAME = 'Local\\AtlasMusic.SecurityPoC.%d' % os.getpid()
results: dict = {'data_dir': DATA, 'pid': os.getpid()}
APP = {}
_orig_init = appmain.App.__init__


def _init(self, *a, **k):
    _orig_init(self, *a, **k)
    APP['app'] = self


appmain.App.__init__ = _init


def log(k, v):
    results[k] = v
    print(f'[poc] {k}: {json.dumps(v, default=str)[:500]}', flush=True)


def wait(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(0.05)
    return False


def js_async(win, expr, timeout=5.0):
    win.evaluate_js('window.__R=undefined;(async()=>{try{window.__R=JSON.stringify(await (' + expr + '))}'
                    'catch(e){window.__R=JSON.stringify({thrown:String(e)})}})();1')
    wait(lambda: win.evaluate_js('window.__R') is not None, timeout)
    raw = win.evaluate_js('window.__R')
    try:
        return json.loads(raw) if raw else None
    except Exception:
        return raw


EXTERNAL = r'''
import json, socket, sys
port, uid = int(sys.argv[1]), sys.argv[2]
def raw(req, timeout=5):
    s = socket.create_connection(('127.0.0.1', port), timeout=timeout); s.sendall(req); data = b''
    try:
        while True:
            c = s.recv(65536)
            if not c: break
            data += c
    except socket.timeout: pass
    s.close()
    head, _, body = data.partition(b'\r\n\r\n')
    hd = {l.split(b':',1)[0].decode().lower(): l.split(b':',1)[1].strip().decode('latin-1') for l in head.split(b'\r\n')[1:] if b':' in l}
    return head.split(b'\r\n',1)[0].decode('latin-1'), hd, body
def get(path, host='127.0.0.1:%d' % port):
    st, h, b = raw(('GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n' % (path, host)).encode('latin-1'))
    return {'status': st, 'len': len(b), 'nosniff': h.get('x-content-type-options'), 'csp': h.get('content-security-policy')}
def post(path, body):
  try:
    st, h, b = raw(('POST %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nOrigin: https://evil.example\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n' % (path, port, len(body))).encode() + body)
    return {'status': st, 'acao': h.get('access-control-allow-origin'), 'body': b[:80].decode('utf-8', 'replace')}
  except OSError as e:
    return {'error': '%s (server closed the connection before the body was sent)' % type(e).__name__}
out = {'index': get('/index.html'), 'root': get('/'), 'localhost_host': get('/index.html', 'localhost:%d' % port),
       'host_spoof_rebinding': get('/index.html', 'attacker.example:%d' % port),
       'host_missing_port': get('/index.html', '127.0.0.1')}
trav = ['/../app/main.py', '/..%2fapp%2fmain.py', '/%2e%2e/app/main.py', '/..%5capp%5cmain.py', '/..\\app\\main.py',
        '/C:/Windows/win.ini', '//?/C:/Windows/win.ini', '/../contracts/PROTOCOL.md', '/core/../../app/main.py',
        '/../backend/audio.py']
out['traversal'] = {p: get(p)['status'] for p in trav}
cmd = json.dumps({'protocol':'1.0','type':'command','name':'window.minimize','request_id':'x','payload':{}})
out['js_api_old_route_with_uid'] = post('/js_api/' + uid, json.dumps({'uid': 'master', 'function': 'send_command', 'params': [cmd]}).encode())
out['js_api_5mb'] = post('/js_api/' + uid, b'{"uid":"' + b'a' * 5_000_000 + b'"}')
print(json.dumps(out))
'''


def probe():
    try:
        _probe()
    except Exception as e:
        import traceback
        log('probe_crashed', traceback.format_exc()[-1500:])
    finally:
        OUT.write_text(json.dumps(results, indent=2, default=str), encoding='utf-8')
        try:
            webview.windows[0].destroy()
        except Exception:
            pass


def audio_threads():
    return [t.name for t in threading.enumerate() if t.name == 'atlasmusic-audio']


def _probe():
    if not wait(lambda: APP.get('app') and APP['app'].hub.ready, 30):
        log('ready', False)
        return
    app = APP['app']
    win = webview.windows[0]
    hub = app.hub
    srv = webview.http.global_server
    import uuid as _uuid
    log('server', {'class': type(srv).__name__, 'address': srv.address, 'root_path': srv.root_path,
                   'uid_version': _uuid.UUID(srv.uid).version, 'js_api_endpoint': srv.js_api_endpoint})
    ns = subprocess.run(['netstat', '-ano', '-p', 'TCP'], capture_output=True, text=True).stdout
    log('listening', [' '.join(l.split()) for l in ns.splitlines()
                      if l.strip().endswith(str(os.getpid())) and 'LISTENING' in l])
    p = subprocess.run([PY, '-I', '-c', EXTERNAL, str(srv.port), srv.uid], capture_output=True, text=True, timeout=120)
    try:
        log('external_process', json.loads(p.stdout.strip().splitlines()[-1]))
    except Exception:
        log('external_process', {'stdout': p.stdout[-1500:], 'stderr': p.stderr[-1500:]})
    log('minimized_after_js_api_post', bool(winutil.user32.IsIconic(app.wctrl.hwnd)))

    # ---- SEC-06: pywebview internals from page JS
    rect0 = winutil.window_rect(app.wctrl.hwnd)
    win.evaluate_js("window.pywebview._jsApiCallback('pywebviewMoveWindow',[5,5],'m');1")
    time.sleep(0.5)
    rect1 = winutil.window_rect(app.wctrl.hwnd)
    log('move_with_wrong_id_blocked', {'before': rect0, 'after': rect1, 'moved': rect0 != rect1})

    def raw_call(name, params, vid='777'):
        return js_async(win, "new Promise(r=>{var n=%s;window.pywebview._returnValuesCallbacks[n]=window.pywebview._returnValuesCallbacks[n]||{};"
                             "window.pywebview._returnValuesCallbacks[n][%s]=function(o){r(o)};"
                             "window.pywebview._jsApiCallback(n,%s,%s);setTimeout(()=>r('no reply'),2000)})"
                        % (json.dumps(name), json.dumps(vid), json.dumps(params), json.dumps(vid)))

    for name in ['__class__', '__class__.__base__.__subclasses__', 'pywebviewStateUpdate', 'pywebviewAsyncCallback']:
        log(f'internal:{name}', raw_call(name, {'key': 'a', 'value': 1} if name == 'pywebviewStateUpdate' else []))
    res = raw_call('send_command', {'a': 1})
    log('send_command_dict_params', json.loads(json.loads(res['value']))['payload'] if isinstance(res, dict) and 'value' in res else res)
    win.evaluate_js("window.__pwn=0;window.pywebview._jsApiCallback('send_command',['{}'],'x\"]=0;window.__pwn=1;//');1")
    time.sleep(1.0)
    log('value_id_injection', win.evaluate_js('window.__pwn'))
    log('normal_send_command', js_async(win, "window.pywebview.api.send_command(JSON.stringify({protocol:'1.0',type:'command',"
                                             "name:'app.get_state',request_id:'n1',payload:{}})).then(x=>Object.keys(JSON.parse(x).payload.data))"))
    from app.hardening import blocked_messages, classify_message
    log('alert_classified', classify_message(json.dumps(['_pywebviewAlert', '"hi"', 'alert'])))
    log('blocked_message_count', blocked_messages.count)

    # ---- SEC-07: flood
    th0 = threading.active_count()
    peak = [th0]
    stop = [False]

    def sampler():
        while not stop[0]:
            peak[0] = max(peak[0], threading.active_count())
            time.sleep(0.005)
    threading.Thread(target=sampler, daemon=True).start()
    w0 = app.settings.writes
    t0 = time.monotonic()
    r = js_async(win, "Promise.all(Array.from({length:2000},(_, i)=>window.pywebview.api.send_command(JSON.stringify("
                      "{protocol:'1.0',type:'command',name:'settings.update',request_id:'f'+i,payload:{key:'offset_ms',value:(i%40)*10}}))))"
                      ".then(a=>{var p=a.map(x=>JSON.parse(x).payload);return {ok:p.filter(x=>x.ok).length,"
                      "internal_error:p.filter(x=>x.error==='INTERNAL_ERROR').length}})", timeout=120)
    dt = time.monotonic() - t0
    stop[0] = True
    time.sleep(0.6)
    app.settings.flush()
    log('flood_2000_settings_update', {'result': r, 'seconds': round(dt, 2), 'threads_before': th0,
                                       'threads_peak': peak[0], 'settings_disk_writes': app.settings.writes - w0,
                                       'pool_handled': app.pool.handled, 'pool_rejected': app.pool.rejected})

    # ---- audio surface
    time.sleep(1.0)
    pulses0 = hub.pulses_delivered
    log('audio_before_fullscreen', {'controller_running': app.audio.running, 'threads': audio_threads(),
                                    'pulses_delivered': pulses0})
    win.evaluate_js("window.__P=0;window.__bus_ok=false;1")
    res = js_async(win, "window.pywebview.api.send_command(JSON.stringify({protocol:'1.0',type:'command',"
                        "name:'window.set_mode',request_id:'fs1',payload:{mode:'fullscreen'}})).then(x=>JSON.parse(x).payload)")
    time.sleep(3.0)
    snap = js_async(win, "window.pywebview.api.send_command(JSON.stringify({protocol:'1.0',type:'command',"
                         "name:'app.get_state',request_id:'g2',payload:{}})).then(x=>Object.keys(JSON.parse(x).payload.data))")
    during = {'set_mode': res, 'controller_running': app.audio.running, 'threads': audio_threads(),
              'pulses_delivered_in_3s': hub.pulses_delivered - pulses0, 'pulses_overwritten': hub.pulses_overwritten,
              'latest_app_error': hub.latest('app.error'), 'get_state_keys': snap,
              'latest_pulse_kept_in_snapshot_source': hub.latest('audio.pulse')}
    log('audio_during_fullscreen', during)
    res = js_async(win, "window.pywebview.api.send_command(JSON.stringify({protocol:'1.0',type:'command',"
                        "name:'window.set_mode',request_id:'fs2',payload:{mode:'full'}})).then(x=>JSON.parse(x).payload)")
    t_exit = time.monotonic()
    stopped = wait(lambda: not audio_threads(), 3.0)
    t_stop = time.monotonic() - t_exit
    p1 = hub.pulses_delivered
    time.sleep(1.5)
    log('audio_after_exit', {'set_mode': res and res.get('ok'), 'controller_running': app.audio.running,
                             'thread_gone': stopped, 'seconds_to_thread_gone_after_response': round(t_stop, 2),
                             'pulses_after_exit_1_5s': hub.pulses_delivered - p1})
    # a pulse emitted while not fullscreen (e.g. a late one) must not be stored in snapshots
    log('files_in_data_dir', sorted(str(p.relative_to(DATA)) for p in Path(DATA).rglob('*') if p.is_file()))
    lf = Path(app.paths.log_file)
    txt = lf.read_text(encoding='utf-8', errors='replace') if lf.exists() else ''
    log('log_audio_lines', [l[:200] for l in txt.splitlines() if 'audio' in l.lower()][:20])
    log('log_max_line_len', max((len(l) for l in txt.splitlines()), default=0))


_orig_start = webview.start


def _start(func=None, args=None, **kw):
    results['webview_start_server_kw'] = getattr(kw.get('server'), '__name__', None)
    return _orig_start(func=probe, args=(), **kw)


webview.start = _start

if __name__ == '__main__':
    rc = appmain.main()
    results['app_exit_code'] = rc
    OUT.write_text(json.dumps(results, indent=2, default=str), encoding='utf-8')
    print('[poc] app exit code', rc, flush=True)
