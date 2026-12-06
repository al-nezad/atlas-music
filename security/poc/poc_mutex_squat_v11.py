"""SEC-09 re-check (v1.1) without touching a running Atlas Music instance.

A private lock name is squatted (so the real `Local\\AtlasMusic.SingleInstance.v1` held by a demo instance is
not involved), the window title is changed to one no window has (so bring_to_front cannot focus a real
Atlas Music window), and message_box is captured instead of shown. Then app.main.main() runs normally.
Run: .venv/Scripts/python.exe security/poc/poc_mutex_squat_v11.py
"""
from __future__ import annotations

import ctypes
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ['ATLASMUSIC_DATA_DIR'] = tempfile.mkdtemp(prefix='atlasmusic-secpoc-mutex11-')
os.environ['ATLASMUSIC_FAKE_SERVICE'] = '1'
os.environ.pop('ATLASMUSIC_SELFTEST', None)

import app.main as appmain  # noqa: E402

name = 'Local\\AtlasMusic.SecurityPoC.Squat.%d' % os.getpid()
appmain.MUTEX_NAME = name
appmain.WINDOW_TITLE = 'AtlasMusic-SecurityPoC-no-such-window'
shown = []
appmain.winutil.message_box = lambda text, title='Atlas Music', warning=False: shown.append(text)

k32 = ctypes.WinDLL('kernel32', use_last_error=True)
k32.CreateMutexW.restype = ctypes.c_void_p
h = k32.CreateMutexW(None, False, name)
print('squatter holds mutex:', bool(h))
t0 = time.monotonic()
rc = appmain.main()
print(f'app exit code {rc} after {time.monotonic() - t0:.2f} s')
print('message shown to user:', [s[:90] for s in shown])
log = Path(os.environ['ATLASMUSIC_DATA_DIR']) / 'local' / 'atlasmusic.log'
print('log line:', [l[24:] for l in log.read_text(encoding='utf-8').splitlines() if 'lock' in l] if log.exists() else None)
k32.CloseHandle(ctypes.c_void_p(h))
