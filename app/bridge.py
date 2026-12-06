"""JS -> Python command bridge.

Exposure model (important): pywebview resolves a JS call by walking `getattr()` over the dotted
function name on the `js_api` object *without* filtering `_private` or dunder names (see
webview/util.py `js_bridge_call` -> `get_nested_attribute`). A leading underscore only hides a
method from the generated `window.pywebview.api` listing; page JS can still invoke it through
`window.pywebview._jsApiCallback('_anything', ...)`. Therefore we pass `js_api=None` and register a
single plain closure via `window.expose(send_command)` (so the JS stub exists).

That alone is not enough: pywebview's own internal message names and the attribute walk from `None`
stay reachable (security/AUDIT.md SEC-06). `app/hardening.py` therefore filters every WebView2 web
message: only `send_command` (dispatched by our bounded pool straight to `Bridge.handle`) and
`pywebviewMoveWindow` (drag regions) get through.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Protocol

from . import protocol as P
from .delivery import EventHub
from .settings import SettingsError, SettingsStore

log = logging.getLogger('atlasmusic.bridge')


class WindowOps(Protocol):
    def set_mode(self, mode: str) -> bool: ...
    def set_on_top(self, on_top: bool) -> bool: ...
    def minimize(self) -> bool: ...
    def request_close(self) -> None: ...


class Bridge:
    def __init__(self, hub: EventHub, settings: SettingsStore,
                 service_getter: Callable[[], Any] | None = None,
                 window_ops: WindowOps | None = None):
        self._hub = hub
        self._settings = settings
        self._service_getter = service_getter or (lambda: None)
        self._window = window_ops
        self.on_ready: Callable[[], None] | None = None   # hook (self-test / diagnostics)
        self.on_setting_changed: Callable[[str, Any], None] | None = None   # App (auto_sync -> service)
        self.open_release_page: Callable[[], bool] | None = None   # App: opens the updater's URL only

    def set_window_ops(self, ops: WindowOps) -> None:
        self._window = ops

    # ---- entry point ---------------------------------------------------------------------------
    def handle(self, message_json: Any) -> str:
        """Never raises. Always returns a JSON `response` envelope string."""
        name = rid = None
        try:
            msg, name, rid, code = P.parse_envelope(message_json)
            if code is not None:
                return self._respond(name, rid, P.err(code))
            validator = P.VALIDATORS.get(name)
            if validator is None:
                return self._respond(name, rid, P.err('UNKNOWN_COMMAND'))
            try:
                payload = validator(msg['payload'])
            except P.Invalid:
                return self._respond(name, rid, P.err('INVALID_ARGUMENT'))
            res = self._dispatch(name, payload)
            return self._respond(name, rid, res)
        except Exception as e:
            log.error('command %s failed: %s', name if isinstance(name, str) else '?', type(e).__name__)
            return self._respond(name, rid, P.err('INTERNAL_ERROR'))

    def _respond(self, name: str | None, rid: str | None, payload: dict) -> str:
        env = P.envelope('response', name or '', payload, rid)
        try:
            return P.dumps(env)
        except (TypeError, ValueError):
            env['payload'] = P.err('INTERNAL_ERROR')
            return P.dumps(env)

    def overload_response(self) -> str:
        return self._respond(None, None, P.err('INTERNAL_ERROR'))

    def js_function(self) -> Callable[..., str]:
        """The one and only function exposed to JS (named `send_command`)."""
        handle = self.handle

        def send_command(message_json=None, *_extra):
            if _extra:
                return handle(None)   # wrong arity -> INVALID_ARGUMENT
            return handle(message_json)

        return send_command

    # ---- routing -------------------------------------------------------------------------------
    def _dispatch(self, name: str, payload: dict) -> dict:
        if name == 'app.get_state':
            return self._get_state()
        if name in P.BACKEND_COMMANDS:
            return self._backend(name, payload)
        if name == 'settings.update':
            return self._settings_update(payload['key'], payload['value'])
        if name == 'window.set_mode':
            return self._set_mode(payload['mode'])
        if name == 'window.minimize':
            if self._window is None or not self._window.minimize():
                return P.err('WINDOW_OPERATION_FAILED')
            return P.ok({})
        if name == 'app.open_release_page':
            # Never takes a URL from the page: the App opens the URL its own update check found.
            if self.open_release_page is None:
                return P.err('NOT_SUPPORTED')
            try:
                return P.ok({}) if self.open_release_page() else P.err('NOT_SUPPORTED')
            except Exception as e:
                log.error('open_release_page failed: %s', type(e).__name__)
                return P.err('INTERNAL_ERROR')
        if name == 'window.close':
            if self._window is None:
                return P.err('WINDOW_OPERATION_FAILED')
            self._window.request_close()   # async: the response is returned first
            return P.ok({})
        return P.err('UNKNOWN_COMMAND')

    def _service(self):
        try:
            return self._service_getter()
        except Exception:
            return None

    def _backend(self, name: str, payload: dict) -> dict:
        svc = self._service()
        if svc is None:
            return P.err('NOT_SUPPORTED')
        try:
            return P.normalize_backend_result(svc.command(name, dict(payload)))
        except Exception as e:
            log.error('backend command %s raised %s', name, type(e).__name__)
            return P.err('INTERNAL_ERROR')

    def _get_state(self) -> dict:
        base = None
        svc = self._service()
        if svc is not None:
            # Called outside the hub lock: the backend may be emitting concurrently.
            try:
                res = P.normalize_backend_result(svc.command('app.get_state', {}))
                if res['ok']:
                    base = res['data']
            except Exception as e:
                log.error('backend app.get_state raised %s', type(e).__name__)
        data = self._hub.go_ready(base, self._settings.snapshot())
        if self.on_ready:
            try:
                self.on_ready()
            except Exception:
                log.exception('on_ready hook failed')
        return P.ok(data)

    def _emit_settings(self) -> dict:
        snap = self._settings.snapshot()
        self._hub.emit('settings.changed', snap)
        return snap

    def apply_setting(self, key: str, value: Any) -> dict:
        """Same path as `settings.update` from the page (tray menu uses it)."""
        return self._settings_update(key, value)

    def _settings_update(self, key: str, value: Any) -> dict:
        try:
            self._settings.update(key, value)
        except SettingsError:
            return P.err('INVALID_ARGUMENT')
        if key == 'always_on_top' and self._window is not None:
            if not self._window.set_on_top(value):
                return P.err('WINDOW_OPERATION_FAILED')
        if self.on_setting_changed is not None:
            try:
                self.on_setting_changed(key, value)
            except Exception as e:
                log.error('setting hook failed: %s', type(e).__name__)
        return P.ok(self._emit_settings())

    def _set_mode(self, mode: str) -> dict:
        log.info('window.set_mode %s requested by the page', mode)   # diagnosability (who asked)
        if self._window is None or not self._window.set_mode(mode):
            return P.err('WINDOW_OPERATION_FAILED')
        try:
            self.record_mode(mode)
        except SettingsError:
            return P.err('INVALID_ARGUMENT')
        return P.ok(self._emit_settings())

    def record_mode(self, mode: str) -> None:
        """Settings side of a mode change. 'fullscreen' is runtime-only (never persisted)."""
        if mode == 'fullscreen':
            self._settings.set_runtime_mode('fullscreen')
        else:
            self._settings.set_runtime_mode(None)
            self._settings.update('mode', mode)

    def mode_changed_externally(self, mode: str) -> None:
        """Window left fullscreen without a command (OS / Alt-Tab / Win+Down). Sync settings + JS."""
        try:
            self.record_mode(mode)
        except SettingsError:
            return
        self._emit_settings()
