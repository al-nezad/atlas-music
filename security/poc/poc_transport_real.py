"""Security PoC (offline, loopback only): LrclibClient with REAL requests/urllib3 against a hostile local server.

lrclib.BASE and lrclib._check_url are patched in-process to point at a throwaway http://127.0.0.1 server
(the production client only talks https://lrclib.net). Tests:
  * slow drip: Content-Length 70000, 1 byte per second (each byte arrives before the 8 s read timeout).
    Does the 15 s TOTAL_DEADLINE_S fire?
  * gzip bomb: ~2 MB of gzip that inflates to ~2 GB. Time and compressed bytes until abort.
Run: .venv/Scripts/python.exe -m security.poc.poc_transport_real
"""
from __future__ import annotations

import ctypes
import gzip
import io
import socket
import sys
import threading
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend import lrclib  # noqa: E402

WAIT_S = 45


class PMC(ctypes.Structure):
    _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                ('a', ctypes.c_size_t), ('b', ctypes.c_size_t), ('c', ctypes.c_size_t), ('d', ctypes.c_size_t),
                ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]


def mem():
    pmc = PMC()
    pmc.cb = ctypes.sizeof(PMC)
    k32 = ctypes.WinDLL('kernel32')
    psapi = ctypes.WinDLL('psapi')
    psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return pmc.WorkingSetSize, pmc.PeakWorkingSetSize


def make_bomb():
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode='wb', compresslevel=9) as g:
        block = b'[' + b' ' * (1024 * 1024 - 1)
        g.write(block)
        z = b' ' * (1024 * 1024)
        for _ in range(2047):
            g.write(z)
    return buf.getvalue()


BOMB = make_bomb()
SENT = {'drip': 0, 'bomb': 0}


class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith('/drip'):
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', '70000')
            self.end_headers()
            try:
                for _ in range(70000):
                    self.wfile.write(b' ')
                    self.wfile.flush()
                    SENT['drip'] += 1
                    time.sleep(1.0)
            except OSError:
                pass
        else:
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Content-Length', str(len(BOMB)))
            self.end_headers()
            try:
                for i in range(0, len(BOMB), 16384):
                    self.wfile.write(BOMB[i:i + 16384])
                    SENT['bomb'] += 16384
            except OSError:
                pass


srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
lrclib._check_url = lambda url: None


def run(path):
    lrclib.BASE = f'http://127.0.0.1:{port}/{path}'
    box = {}

    def target():
        t0 = time.monotonic()
        try:
            lrclib.LrclibClient().search(q='x')
            box['r'] = 'returned'
        except Exception as e:  # noqa: BLE001
            box['r'] = f'{type(e).__name__}: {e}'
        box['t'] = time.monotonic() - t0

    th = threading.Thread(target=target, daemon=True)
    th.start()
    th.join(WAIT_S)
    return box if box else {'r': f'STILL BLOCKED after {WAIT_S} s (TOTAL_DEADLINE_S={lrclib.TOTAL_DEADLINE_S})'}


print(f'gzip bomb: {len(BOMB)} compressed bytes -> ~2048 MiB inflated')
r = run('bomb')
print(f'bomb : {r}; compressed bytes written by server before client aborted: {SENT["bomb"]}')
r = run('drip')
print(f'drip : {r}; bytes dripped so far {SENT["drip"]}')
