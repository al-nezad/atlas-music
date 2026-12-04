"""Second Python->JS path: the send_command RETURN value (e.g. app.get_state carrying GSMTC titles) is
delivered by pywebview's own f-string evaluate_js (webview/util.py js_bridge_call._call, lines 254-266),
not by app/delivery.py. This PoC rebuilds that exact script offline with hostile titles and executes it
in Node with a stub `window`, checking the title round-trips byte-exactly and no marker global is set.
Also does the same for the event path (delivery.py). Run: .venv/Scripts/python.exe -m security.poc.poc_return_path
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import protocol as P  # noqa: E402
from app.bridge import Bridge  # noqa: E402
from app.delivery import EventHub  # noqa: E402
from app.settings import SettingsStore  # noqa: E402

EVIL = ('\'"\\    </script><script>globalThis.PWN=1</script> ${globalThis.PWN=2} `x` '
        '\');globalThis.PWN=3;// "]);globalThis.PWN=4;// \ud800 \x00 \r\n end')
track = {'track_id': 't-1', 'title': EVIL, 'artist': EVIL, 'album': '', 'duration_ms': 1, 'source_app': EVIL,
         'artwork': None}


class Svc:
    def command(self, name, payload):
        return {'ok': True, 'error': None, 'data': {'track': track}}


hub = EventHub(autostart=False)
br = Bridge(hub, SettingsStore(Path('nonexistent-settings.json')), lambda: Svc())
ret = br.handle(P.dumps(P.envelope('command', 'app.get_state', {}, 'r1')))

# exactly what webview/util.py js_bridge_call._call does with the return value:
result = json.dumps(ret).replace('\\', '\\\\').replace("'", "\\'")
retval = f"{{value: '{result}'}}"
func_name, value_id = 'send_command', '123456'
script_return = f'window.pywebview._returnValuesCallbacks["{func_name}"]["{value_id}"]({retval})'

# event path (app/delivery.py)
script_event = 'window.__APP__.receive(' + P.dumps(P.envelope('event', 'track.changed', track)) + ')'

node = r'''
const fs = require('fs');
const [a, b, expect] = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = {};
globalThis.window = globalThis;
window.pywebview = {_returnValuesCallbacks: {send_command: {'123456': (o) => {
  const env = JSON.parse(JSON.parse(o.value)); out.ret_title = env.payload.data.track.title; }}}};
window.__APP__ = {receive: (m) => { out.evt_title = m.payload.title; }};
eval(a); eval(b);
out.ret_ok = out.ret_title === expect; out.evt_ok = out.evt_title === expect;
out.PWN = globalThis.PWN === undefined ? null : globalThis.PWN;
out.ascii_only = /^[\x20-\x7e]*$/.test(a) && /^[\x20-\x7e]*$/.test(b);
delete out.ret_title; delete out.evt_title;
console.log(JSON.stringify(out));
'''
expect = json.loads(json.dumps(EVIL))  # same string as seen by JS (lone surrogate kept as \ud800 escape)
p = subprocess.run(['node', '-e', node], input=json.dumps([script_return, script_event, expect]),
                   capture_output=True, text=True, encoding='utf-8')
print('return path script (first 160 ch):', script_return[:160])
print('node result:', p.stdout.strip() or p.stderr[-500:])
