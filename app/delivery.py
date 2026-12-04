"""Python -> JS event delivery.

* `emit(name, payload)` may be called from any thread (backend loop, window worker...).
* Every event updates "latest payload per event name" (the `app.get_state` snapshot source).
* Nothing is sent to JS before the ready signal (first `app.get_state` of the current document).
* After ready, one dedicated sender thread drains a queue and calls
  `evaluate("window.__APP__.receive(" + json.dumps(env, ensure_ascii=True) + ")")`.
* Pending `clock.sync` events are coalesced (only the newest is kept, moved to the tail so it never
  overtakes the `track.changed` it belongs to).
* `reset()` (new document loaded) drops readiness + queue; a generation counter discards anything
  that was queued for the previous document.
"""
from __future__ import annotations

import collections
import json
import logging
import threading
import time
from typing import Any, Callable

from .protocol import EVENT_TO_STATE_KEY, KNOWN_EVENTS, dumps, envelope

log = logging.getLogger('starlyrics.delivery')

COALESCE = frozenset({'clock.sync'})
DEFAULT_APP_STATE = {'status': 'starting', 'message': None}


class EventHub:
    def __init__(self, evaluate: Callable[[str], Any] | None = None, *,
                 first_delivery_delay: float = 0.3, max_queue: int = 256,
                 eval_timeout: float = 10.0, autostart: bool = True):
        self._evaluate = evaluate
        self._cond = threading.Condition(threading.Lock())
        self._latest: dict[str, Any] = {}
        self._queue: collections.deque = collections.deque()
        self._ready = False
        self._gen = 0
        self._hold_until = 0.0
        self._first_delay = first_delivery_delay
        self._max_queue = max_queue
        self._eval_timeout = eval_timeout
        self._stopped = False
        self._sender_id = 0
        self._inflight_since: float | None = None
        self._overflow_logged = False
        self.delivered = 0          # counters (diagnostics / self-test)
        self.dropped = 0
        self.coalesced = 0
        self.emitted: dict[str, int] = {}   # per-event-name counts (names only, no payloads)
        if autostart:
            self.start()

    # ---- wiring --------------------------------------------------------------------------------
    def set_evaluator(self, evaluate: Callable[[str], Any]) -> None:
        with self._cond:
            self._evaluate = evaluate

    def start(self) -> None:
        with self._cond:
            self._spawn_sender_locked()

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._queue.clear()
            self._cond.notify_all()

    def _spawn_sender_locked(self) -> None:
        self._sender_id += 1
        t = threading.Thread(target=self._sender_loop, args=(self._sender_id,),
                             name=f'starlyrics-sender-{self._sender_id}', daemon=True)
        t.start()

    # ---- state ---------------------------------------------------------------------------------
    @property
    def ready(self) -> bool:
        with self._cond:
            return self._ready

    @property
    def generation(self) -> int:
        with self._cond:
            return self._gen

    def pending(self) -> list[str]:
        with self._cond:
            return [item[1] for item in self._queue]

    def latest(self, name: str, default: Any = None) -> Any:
        with self._cond:
            return self._latest.get(name, default)

    # ---- producer side -------------------------------------------------------------------------
    def emit(self, name: str, payload: Any) -> None:
        if name not in KNOWN_EVENTS:
            log.warning('emit: unknown event dropped: %.64s', str(name))
            return
        try:
            # Freeze the payload (callers may mutate their dicts later) and prove it serializes.
            frozen_json = dumps(payload)
            frozen = json.loads(frozen_json)
            script = 'window.__APP__.receive(' + dumps(envelope('event', name, frozen)) + ')'
        except (TypeError, ValueError):
            log.error('emit: payload for %s is not JSON-serializable; dropped', name)
            return
        with self._cond:
            if self._stopped:
                return
            self._latest[name] = frozen
            self.emitted[name] = self.emitted.get(name, 0) + 1
            if not self._ready:
                return
            if name in COALESCE:
                before = len(self._queue)
                self._queue = collections.deque(i for i in self._queue if i[1] != name)
                self.coalesced += before - len(self._queue)
            self._queue.append((self._gen, name, script))
            if len(self._queue) > self._max_queue:
                self._drop_one_locked()
            self._check_hung_sender_locked()
            self._cond.notify()

    def _drop_one_locked(self) -> None:
        for i, item in enumerate(self._queue):
            if item[1] in COALESCE:
                del self._queue[i]
                break
        else:
            self._queue.popleft()
        self.dropped += 1
        if not self._overflow_logged:
            log.warning('event queue overflow; dropping oldest events')
            self._overflow_logged = True

    def _check_hung_sender_locked(self) -> None:
        if self._inflight_since is not None and time.monotonic() - self._inflight_since > self._eval_timeout:
            log.error('evaluate_js appears hung; starting a replacement sender')
            self._inflight_since = None
            self._spawn_sender_locked()

    # ---- ready signal --------------------------------------------------------------------------
    def go_ready(self, base: dict | None, settings: dict) -> dict:
        """Called while handling `app.get_state`. Builds the snapshot and switches to live delivery
        atomically w.r.t. emit(): every event is either in the snapshot or delivered afterwards."""
        with self._cond:
            data: dict[str, Any] = {}
            if isinstance(base, dict):
                for key in ('track', 'lyrics', 'clock', 'playback', 'app'):
                    if key in base:
                        data[key] = base[key]
            for event, key in EVENT_TO_STATE_KEY.items():
                if key != 'settings' and event in self._latest:
                    data[key] = self._latest[event]
            for key in ('track', 'lyrics', 'clock', 'playback'):
                data.setdefault(key, None)
            if not isinstance(data.get('app'), dict):
                data['app'] = dict(DEFAULT_APP_STATE)   # never null: the frozen store maps null -> ready
            data['settings'] = dict(settings)
            self._latest['settings.changed'] = dict(settings)
            self._queue.clear()               # the snapshot supersedes anything queued
            self._ready = True
            self._hold_until = time.monotonic() + self._first_delay
            self._cond.notify_all()
            return data

    def reset(self) -> None:
        """New document: stop delivering until the next ready signal."""
        with self._cond:
            self._ready = False
            self._gen += 1
            self._queue.clear()
            self._cond.notify_all()

    # ---- consumer side -------------------------------------------------------------------------
    def _sender_loop(self, my_id: int) -> None:
        while True:
            with self._cond:
                while not self._stopped and my_id == self._sender_id and not (self._ready and self._queue):
                    self._cond.wait(1.0)
                if self._stopped or my_id != self._sender_id:
                    return
                wait = self._hold_until - time.monotonic()
                if wait > 0:
                    self._cond.wait(wait)
                    continue
                gen, name, script = self._queue.popleft()
                if gen != self._gen or not self._ready:
                    continue
                evaluate = self._evaluate
                self._inflight_since = time.monotonic()
            try:
                if evaluate is not None:
                    evaluate(script)
                    self.delivered += 1
            except Exception as e:  # page navigating away, window closing...
                log.warning('event delivery failed for %s: %s', name, type(e).__name__)
            finally:
                with self._cond:
                    if my_id == self._sender_id:
                        self._inflight_since = None
