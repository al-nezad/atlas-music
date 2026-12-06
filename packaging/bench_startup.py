r"""Cold/warm start benchmark for a built AtlasMusic.exe (A8: onefile vs onedir).

    python packaging/bench_startup.py <exe> [runs]

Each run: fresh temp data dir, launch, measure (a) a visible top-level window of that exe and (b) the
page "ready signal" line in the app log; then kill the process tree. Prints JSON.
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time

u, k32 = ctypes.WinDLL('user32'), ctypes.WinDLL('kernel32')
u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
u.IsWindowVisible.argtypes = [ctypes.c_void_p]
u.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
k32.OpenProcess.restype = ctypes.c_void_p
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_wchar_p, ctypes.POINTER(wt.DWORD)]
k32.CloseHandle.argtypes = [ctypes.c_void_p]
EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)


def image_path(pid):
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return ''
    buf, n = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
    ok = k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
    k32.CloseHandle(h)
    return buf.value if ok else ''


def app_window(exe):
    want, found = os.path.normcase(exe), []

    def cb(hwnd, _):
        pid = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if u.IsWindowVisible(hwnd):
            t = ctypes.create_unicode_buffer(64)
            u.GetWindowTextW(hwnd, t, 64)
            if t.value == 'Atlas Music' and os.path.normcase(image_path(pid.value)) == want:
                found.append(hwnd)
        return True
    u.EnumWindows(EnumProc(cb), 0)
    return found[0] if found else None


def one_run(exe, timeout=40):
    data = tempfile.mkdtemp(prefix='sl-bench-')
    env = dict(os.environ, ATLASMUSIC_DATA_DIR=data, ATLASMUSIC_NO_UPDATE_CHECK='1')
    log = os.path.join(data, 'local', 'atlasmusic.log')
    t0 = time.perf_counter()
    p = subprocess.Popen([exe], env=env)
    t_win = t_ready = None
    try:
        while time.perf_counter() - t0 < timeout and (t_win is None or t_ready is None):
            if t_win is None and app_window(exe):
                t_win = time.perf_counter() - t0
            if t_ready is None and os.path.exists(log):
                with open(log, encoding='utf-8', errors='replace') as f:
                    if 'ready signal' in f.read():
                        t_ready = time.perf_counter() - t0
            time.sleep(0.02)
    finally:
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)], capture_output=True)
        time.sleep(1.0)
    return {'window_s': round(t_win, 3) if t_win else None, 'ready_s': round(t_ready, 3) if t_ready else None}


def main(exe, runs=5):
    exe = os.path.abspath(exe)
    res = [one_run(exe) for _ in range(runs)]
    med = lambda k: statistics.median([r[k] for r in res if r[k] is not None]) if any(r[k] for r in res) else None  # noqa: E731
    out = {'exe': exe, 'first': res[0], 'median_window_s': med('window_s'), 'median_ready_s': med('ready_s'),
           'runs': res}
    print(json.dumps(out))
    return 0 if all(r['window_s'] for r in res) else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 5))
