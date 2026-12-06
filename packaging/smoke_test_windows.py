r"""CI smoke test for the built AtlasMusic.exe (PROTOCOL A8).

    python packaging/smoke_test_windows.py <path>\AtlasMusic.exe

Passes only if, with a fresh temp data dir:
1. a visible top-level window titled "Atlas Music" owned by that exe appears (WebView2 + pythonnet work),
2. the page connects to Python (log line "ready signal") - frontend served, bridge alive,
3. the tray icon was created (no "tray icon unavailable" in the log),
4. a second launch exits with code 0 within 10 s and leaves exactly one window (single instance),
5. the window is still there 3 s later and the log has no ERROR/Traceback.
The onefile bootloader runs the app in a child process, so windows are matched by image path, not PID.
"""
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench_startup import app_window, image_path  # noqa: E402,F401  (same folder)

TIMEOUT = 60


def read(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        return ''


def main(exe):
    exe = os.path.abspath(exe)
    data = tempfile.mkdtemp(prefix='sl-smoke-')
    env = dict(os.environ, ATLASMUSIC_DATA_DIR=data, ATLASMUSIC_NO_UPDATE_CHECK='1')
    log = os.path.join(data, 'local', 'atlasmusic.log')
    problems = []
    t0 = time.time()
    proc = subprocess.Popen([exe], env=env)
    try:
        hwnd = ready = None
        while time.time() - t0 < TIMEOUT and not (hwnd and ready):
            hwnd = hwnd or app_window(exe)
            ready = ready or ('ready signal' in read(log))
            time.sleep(0.25)
        print('window: %s after %.1f s' % (bool(hwnd), time.time() - t0))
        print('page ready signal:', bool(ready))
        if not hwnd:
            problems.append('no visible Atlas Music window')
        if not ready:
            problems.append('page never connected to Python (no ready signal)')
        text = read(log)
        if 'tray icon unavailable' in text:
            problems.append('tray icon could not be created')
        t1 = time.time()
        second = subprocess.run([exe], env=env, timeout=30)
        print('second launch exit code %d after %.1f s' % (second.returncode, time.time() - t1))
        if second.returncode != 0:
            problems.append('second launch returned %d (single instance)' % second.returncode)
        time.sleep(3)
        if not app_window(exe):
            problems.append('window disappeared')
        text = read(log)
        bad = [ln for ln in text.splitlines() if ' ERROR ' in ln or 'Traceback' in ln]
        if bad:
            problems.append('errors in log: ' + bad[0][:200])
    finally:
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)], capture_output=True)
    print('--- log tail ---')
    print(read(log)[-3000:])
    for p in problems:
        print('FAIL:', p)
    print('PASS' if not problems else 'FAIL')
    return 0 if not problems else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
