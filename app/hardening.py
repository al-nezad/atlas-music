"""Hardening around pywebview 6.2.1 internals (security/AUDIT.md SEC-06, SEC-07, SEC-08).

SEC-06  `install_message_filter()` class-patches `EdgeChrome.on_script_notify` (the WebView2
        WebMessageReceived handler). Only two page->Python messages are accepted:
          * `send_command` with exactly one string argument (<= 70 000 chars) and a value_id matching
            pywebview's own id format; it is dispatched by *our* bounded pool (SEC-07), not by
            pywebview's thread-per-call `js_bridge_call`;
          * `pywebviewMoveWindow` with id "move" and two bounded ints (drag regions need it).
        Everything else (`_pywebviewAlert`, `pywebviewStateUpdate/Delete`, `pywebviewEventHandler`,
        `pywebviewAsyncCallback`, `FilesDropped`, dotted attribute walks, malformed ids) is dropped
        and logged (name truncated, rate-limited).
SEC-07  `CommandPool`: 4 worker threads, at most 256 queued commands; beyond that a command is
        answered with INTERNAL_ERROR by one extra thread (queue of 64, SEC-17); past that it is
        dropped without a reply. No thread is ever spawned per call.
SEC-08  `AtlasMusicServer`: pywebview's BottleServer minus the `/js_api/<uid>` route, with an exact
        Host-header allowlist (127.0.0.1:<port>, localhost:<port>), nosniff/no-store/
        frame-ancestors headers and a non-reflecting error page. `TruncatingFilter` caps every log
        record (pywebview logs page-supplied names/bodies verbatim).

Version guard: these patch pywebview internals verified against 6.2.1 only. On any other version the
patches are still attempted when the hooked attributes exist, and a warning is logged; if a hook
point is missing, the app refuses to start (fail closed) unless ATLASMUSIC_ALLOW_UNPATCHED=1.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from typing import Any, Callable

log = logging.getLogger('atlasmusic.hardening')

TESTED_PYWEBVIEW = '6.2.1'
VALUE_ID_RE = re.compile(r'^[0-9e-]{1,24}$')     # api.js: (Math.random() + "").substring(2)
MAX_COMMAND_CHARS = 70_000
MAX_RAW_CHARS = 1_000_000
MAX_MOVE = 100_000


class HardeningError(RuntimeError):
    pass


def pywebview_version() -> str:
    try:
        from importlib.metadata import version
        return version('pywebview')
    except Exception:
        return '?'


# ---- SEC-06: message allowlist ----------------------------------------------------------------
def classify_message(raw: Any) -> tuple[str, Any, str] | None:
    """Parse a WebMessage (the JSON text WebView2 hands us) and return (kind, param, value_id) for
    allowed messages, None for anything else. A `send_command` with a valid value_id but bad
    arguments yields ('reject', None, value_id) so the page promise still gets INVALID_ARGUMENT.
    Pure function (unit-tested)."""
    try:
        if not isinstance(raw, str) or len(raw) > MAX_RAW_CHARS:
            return None
        msg = json.loads(raw)
        if not (isinstance(msg, list) and len(msg) == 3):
            return None
        name, params_json, value_id = msg
        if not isinstance(name, str) or not isinstance(params_json, str) or not isinstance(value_id, str):
            return None
        if name == 'send_command':
            if not VALUE_ID_RE.match(value_id):
                return None
            try:
                params = json.loads(params_json) if len(params_json) <= MAX_COMMAND_CHARS + 64 else None
            except (ValueError, RecursionError):
                params = None
            if not (isinstance(params, list) and len(params) == 1 and isinstance(params[0], str)
                    and len(params[0]) <= MAX_COMMAND_CHARS):
                return 'reject', None, value_id
            return 'send_command', params[0], value_id
        if name == 'pywebviewMoveWindow':
            if value_id != 'move' or len(params_json) > 64:
                return None
            params = json.loads(params_json)
            if not (isinstance(params, list) and len(params) == 2 and all(
                    isinstance(v, int) and not isinstance(v, bool) and -MAX_MOVE <= v <= MAX_MOVE for v in params)):
                return None
            return 'move', params, value_id
    except (ValueError, RecursionError, TypeError):
        return None
    return None


class _BlockLog:
    """Rate-limited logging of dropped messages (no payloads, name truncated)."""

    def __init__(self, per_minute: int = 20):
        self._times: collections.deque = collections.deque()
        self._limit = per_minute
        self._lock = threading.Lock()
        self.count = 0

    def __call__(self, raw: Any) -> None:
        with self._lock:
            self.count += 1
            now = time.monotonic()
            while self._times and now - self._times[0] > 60:
                self._times.popleft()
            if len(self._times) >= self._limit:
                return
            self._times.append(now)
        name = '?'
        try:
            m = json.loads(raw) if isinstance(raw, str) and len(raw) < 4096 else None
            if isinstance(m, list) and m and isinstance(m[0], str):
                name = m[0][:48]
            elif isinstance(m, str):
                name = m[:48]
        except Exception:
            pass
        log.warning('blocked page->python message %r', name)


blocked_messages = _BlockLog()


def _return_script(value_id: str, result_json: str) -> str:
    # Identical to pywebview's js_bridge_call return path (util.py) but value_id is regex-validated.
    escaped = json.dumps(result_json).replace('\\', '\\\\').replace("'", "\\'")
    return (f'window.pywebview._returnValuesCallbacks["send_command"]["{value_id}"]'
            f"({{value: '{escaped}'}})")


def install_message_filter() -> None:
    from webview.platforms import edgechromium as ec   # imports pythonnet; call before webview.start
    orig = getattr(getattr(ec, 'EdgeChrome', None), 'on_script_notify', None)
    if orig is None:
        raise HardeningError('pywebview EdgeChrome.on_script_notify not found')
    if getattr(orig, '_atlasmusic_filter', False):
        return

    def filtered(self, sender, args):
        try:
            raw = args.get_WebMessageAsJson()
        except Exception:
            return
        verdict = classify_message(raw)
        if verdict is None:
            blocked_messages(raw)
            return
        kind, param, value_id = verdict
        if kind == 'move':
            return orig(self, sender, args)
        pool = getattr(self.pywebview_window, '_atlasmusic_pool', None)
        if pool is None:
            blocked_messages(raw)
            return
        if kind == 'reject':
            blocked_messages(raw)
            pool.reject(value_id)
            return
        pool.submit(param, value_id)

    filtered._atlasmusic_filter = True
    ec.EdgeChrome.on_script_notify = filtered


# ---- SEC-07: bounded command pool --------------------------------------------------------------
class CommandPool:
    """Runs `handle(message_json) -> str` on a few workers and sends the result back through
    `respond(script)`. Overload is answered immediately (no new threads)."""

    def __init__(self, handle: Callable[[Any], str], respond: Callable[[str], Any],
                 overload: Callable[[], str], workers: int = 4, max_queue: int = 256,
                 invalid: Callable[[], str] | None = None, max_overflow: int = 64):
        self._handle = handle
        self._respond = respond
        self._overload = overload
        self._q: queue.Queue = queue.Queue(maxsize=max_queue)
        self._invalid = invalid or overload
        # SEC-17: bounded. Overflowing commands get INTERNAL_ERROR while this has room; beyond it
        # they are dropped without a reply (that page promise never settles) and counted.
        self._overflow: queue.Queue = queue.Queue(maxsize=max_overflow)
        self.dropped = 0
        self.rejected = 0
        self.handled = 0
        for i in range(workers):
            threading.Thread(target=self._work, name=f'atlasmusic-cmd-{i}', daemon=True).start()
        threading.Thread(target=self._work_overflow, name='atlasmusic-cmd-overflow', daemon=True).start()

    def submit(self, message_json: str, value_id: str) -> None:
        """Called on the GUI thread: must never block or evaluate JS here."""
        try:
            self._q.put_nowait((message_json, value_id))
        except queue.Full:
            self.rejected += 1
            self._put_overflow(value_id, self._overload)   # INTERNAL_ERROR, one thread

    def reject(self, value_id: str) -> None:
        """Malformed send_command (GUI thread): answer INVALID_ARGUMENT without touching the bridge."""
        self._put_overflow(value_id, self._invalid)

    def _put_overflow(self, value_id: str, make: Callable[[], str]) -> None:
        try:
            self._overflow.put_nowait((value_id, make))
        except queue.Full:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 1000 == 0:
                log.warning('command flood: %d commands dropped without reply', self.dropped)

    def _work_overflow(self) -> None:
        while True:
            value_id, make = self._overflow.get()
            self._send(value_id, make())

    def _send(self, value_id: str, result_json: str) -> None:
        try:
            self._respond(_return_script(value_id, result_json))
        except Exception as e:
            log.warning('command response failed: %s', type(e).__name__)

    def _work(self) -> None:
        while True:
            message_json, value_id = self._q.get()
            try:
                result = self._handle(message_json)
            except Exception:
                result = self._overload()
            self.handled += 1
            self._send(value_id, result)


# ---- SEC-08: local HTTP server -------------------------------------------------------------------
MAX_DRAIN_BYTES = 1024 * 1024
SECURITY_HEADERS = {
    'X-Content-Type-Options': 'nosniff',
    'Cache-Control': 'no-cache, no-store, must-revalidate',
    'Content-Security-Policy': "frame-ancestors 'none'",
    'Cross-Origin-Resource-Policy': 'same-origin',
    'Referrer-Policy': 'no-referrer',
}

def make_server_class():
    import bottle
    from webview import http as wvhttp

    class AtlasMusicServer(wvhttp.BottleServer):
        allowed_hosts: frozenset = frozenset()

        @classmethod
        def start_server(cls, urls, http_port, keyfile=None, certfile=None):
            from webview import _state
            server = cls()
            server.uid = str(uuid.uuid4())
            local_urls = [u.split('#')[0] for u in urls if wvhttp.is_local_url(u)]
            common_path = os.path.commonpath(local_urls) if local_urls else None
            if common_path is not None and not os.path.isdir(wvhttp.abspath(common_path)):
                common_path = os.path.dirname(common_path)
            server.root_path = wvhttp.abspath(common_path) if common_path is not None else None
            server.port = http_port or wvhttp._get_random_port()
            hosts = frozenset({f'127.0.0.1:{server.port}', f'localhost:{server.port}'})
            app = bottle.Bottle()

            def deny(code: int):
                bottle.response.status = code
                bottle.response.content_type = 'text/plain'
                return ''

            @app.route('/', method=['GET', 'HEAD'])
            @app.route('/<file:path>', method=['GET', 'HEAD'])
            def asset(file='index.html'):
                if bottle.request.get_header('Host', '') not in hosts:
                    return deny(403)        # DNS rebinding / foreign Host
                if not server.root_path:
                    return deny(404)
                resp = bottle.static_file(file, root=server.root_path)
                for k, v in SECURITY_HEADERS.items():   # static_file returns its own HTTPResponse
                    resp.set_header(k, v)
                return resp

            @app.route('/', method=['POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS'])
            @app.route('/<file:path>', method=['POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS'])
            def refuse(file=''):
                # Drain (and discard) a bounded request body before answering, so Windows doesn't
                # turn "close with unread data" into a TCP RST. Nothing is stored or logged.
                try:
                    n = int(bottle.request.environ.get('CONTENT_LENGTH') or 0)
                except ValueError:
                    n = 0
                if n > MAX_DRAIN_BYTES:
                    bottle.response.set_header('Connection', 'close')
                    return deny(413)
                stream = bottle.request.environ['wsgi.input']
                while n > 0:
                    chunk = stream.read(min(n, 65536))
                    if not chunk:
                        break
                    n -= len(chunk)
                return deny(405)

            def plain_error(err):
                bottle.response.content_type = 'text/plain'
                return ''
            app.default_error_handler = plain_error

            server.thread = threading.Thread(
                target=lambda: bottle.run(app=app, server=wvhttp.ThreadedAdapter, host='127.0.0.1',
                                          port=server.port, quiet=True),
                daemon=True)
            server.thread.start()
            server.running = True
            server.address = f'http://127.0.0.1:{server.port}/'
            cls.common_path = common_path
            server.common_path = common_path
            server.js_api_endpoint = None       # route not registered
            server.allowed_hosts = hosts
            return server.address, common_path, server

    return AtlasMusicServer


# ---- log record cap ----------------------------------------------------------------------------
class TruncatingFilter(logging.Filter):
    """Caps every record (message + args rendered) so page/attacker-supplied strings can't create
    multi-MB log lines."""

    def __init__(self, limit: int = 2000):
        super().__init__()
        self.limit = limit

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        if len(msg) > self.limit:
            record.msg = msg[:self.limit] + f'... [truncated {len(msg) - self.limit} chars]'
            record.args = None
        if record.exc_text and len(record.exc_text) > 8 * self.limit:
            record.exc_text = record.exc_text[:8 * self.limit]
        return True


class TeardownRaceFilter(logging.Filter):
    """An evaluate_js that was already in flight when the window started closing can land after
    WebView2 is disposed; pywebview then logs a full ERROR traceback (ObjectDisposedException).
    New calls are blocked by the closing guard, so only that in-flight race remains: once the
    window is closing, those records are replaced by one INFO line."""

    def __init__(self, closing: Callable[[], bool]):
        super().__init__()
        self._closing = closing
        self.suppressed = 0

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if not self._closing() or 'Error occurred in script' not in record.getMessage():
                return True
            exc = record.exc_info[1] if record.exc_info else None
            if exc is None or 'ObjectDisposed' not in (type(exc).__name__ + str(exc)):
                return True
        except Exception:
            return True
        self.suppressed += 1
        if self.suppressed == 1:
            log.info('in-flight evaluate_js hit the disposed WebView2 during close (ignored)')
        return False


def install_all(window, handle: Callable[[Any], str], overload: Callable[[], str],
                invalid: Callable[[], str] | None = None) -> CommandPool:
    """Called once before webview.start(). Raises HardeningError if a hook point is missing."""
    v = pywebview_version()
    if v != TESTED_PYWEBVIEW:
        log.warning('pywebview %s is not the tested version %s; re-verify app/hardening.py', v, TESTED_PYWEBVIEW)
    install_message_filter()
    def respond(script):
        if getattr(window, '_atlasmusic_closing', lambda: False)():
            return None
        return window.evaluate_js(script)
    pool = CommandPool(handle, respond, overload, invalid=invalid)
    window._atlasmusic_pool = pool
    return pool
