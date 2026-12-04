"""Auto-sync switch (PROTOCOL A5): tells the lyrics service whether it may capture for auto-sync.

effective = settings.auto_sync AND session not locked. Unlike the fullscreen beat glow (SEC-16/19),
this is NOT gated on window mode/visibility/foreground: auto-sync listens in every mode while music
plays (privacy: UI indicator + toggle). It is stopped while the workstation is locked. Display-off
without a lock is not detected. `service.set_auto_sync(bool)` is optional on the service side; if it
is missing or raises, this is logged once and ignored. Never raises into the caller.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

log = logging.getLogger('starlyrics.autosync')


class AutoSyncSwitch:
    def __init__(self, service_getter: Callable[[], Any], setting_getter: Callable[[], bool],
                 locked: Callable[[], bool], interval: float = 1.0):
        self._service = service_getter
        self._setting = setting_getter
        self._locked = locked
        self._interval = interval
        self._applied: bool | None = None
        self._lock = threading.Lock()
        self._warned = False
        self._stop = threading.Event()
        self.calls: list[bool] = []          # diagnostics/tests

    def effective(self) -> bool:
        try:
            locked = bool(self._locked())
        except Exception:
            locked = False
        return bool(self._setting()) and not locked

    def refresh(self, force: bool = False) -> None:
        want = self.effective()
        with self._lock:
            if not force and want == self._applied:
                return
            svc = self._service()
            fn = getattr(svc, 'set_auto_sync', None) if svc is not None else None
            if fn is None:
                if not self._warned and svc is not None:
                    self._warned = True
                    log.info('service has no set_auto_sync(); auto-sync switch not applied')
                return
            try:
                fn(want)
            except Exception as e:
                log.warning('set_auto_sync failed: %s', type(e).__name__)
                return
            self._applied = want
            self.calls.append(want)
            log.info('auto-sync %s', 'enabled' if want else 'disabled')

    def start(self) -> None:
        self.refresh(force=True)

        def loop():
            while not self._stop.wait(self._interval):
                self.refresh()
        threading.Thread(target=loop, name='starlyrics-autosync', daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
