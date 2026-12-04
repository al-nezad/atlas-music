"""Security PoC: single-instance mutex squatting (startup DoS by any process in the same logon session).

Holds the named mutex `Local\\StarLyrics.SingleInstance.v1` (no window titled "StarLyrics" exists), then
starts the real app (temp data dir, fake service) and shows that it exits immediately with code 0 and
no message. Run: .venv/Scripts/python.exe security/poc/poc_mutex_squat.py
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
k32 = ctypes.WinDLL('kernel32', use_last_error=True)
k32.CreateMutexW.restype = ctypes.c_void_p
h = k32.CreateMutexW(None, False, 'Local\\StarLyrics.SingleInstance.v1')
print('squatter holds mutex:', bool(h), 'last_error', ctypes.get_last_error())
env = dict(os.environ, STARLYRICS_DATA_DIR=tempfile.mkdtemp(prefix='starlyrics-secpoc-mutex-'),
           STARLYRICS_FAKE_SERVICE='1')
env.pop('STARLYRICS_SELFTEST', None)
t0 = time.monotonic()
p = subprocess.run([sys.executable, str(ROOT / 'run.py')], env=env, capture_output=True, text=True, timeout=60)
print(f'app exit code {p.returncode} after {time.monotonic() - t0:.2f} s; stdout={p.stdout!r} stderr={p.stderr[-200:]!r}')
log = Path(env['STARLYRICS_DATA_DIR']) / 'local' / 'starlyrics.log'
print('log file written:', log.exists())
k32.CloseHandle(ctypes.c_void_p(h))
