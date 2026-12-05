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

from .protocol import EVENT_TO_STATE_KEY, KNOWN_EVENTS, LOSSY_EVENTS, dumps, envelope

log = logging.getLogger('starlyrics.delivery')

COALESCE = frozenset({'clock.sync'})
DEFAULT_APP_STATE = {'status': 'starting', 'message': None}


class EventHub:
    def __init__(self, evaluate: Callable[[str], Any] | None = None, *,
                 first_delivery_delay: float = 0.3, max_queue: int = 256,
                 eval_timeout: float = 10.0, autostart: bool = True, pulse_hz: float = 30.0):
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
        # lossy pulse slot (separate lock + thread)
        self._pcond = threading.Condition(threading.Lock())
        self._pulse: tuple[int, str] | None = None
        self.pulse_hz = pulse_hz
        self.pulses_delivered = 0
        self.pulses_overwritten = 0
        self.pulse_eval_ms: collections.deque = collections.deque(maxlen=600)
        self.app_version: str | None = None   # set by the App (VERSION file)
        self.observer = None                  # observer(name, frozen_payload) after each non-lossy emit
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
        threading.Thread(target=self._pulse_loop, name='starlyrics-pulse', daemon=True).start()

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._queue.clear()
            self._cond.notify_all()
        with self._pcond:
            self._pulse = None
            self._pcond.notify_all()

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
        if name in LOSSY_EVENTS:
            self._emit_lossy(name, payload)
            return
        if name == 'app.state' and isinstance(payload, dict) and self.app_version:
            payload = dict(payload, version=self.app_version)     # A8: version in app.state
        try:
            # Freeze the payload (callers may mutate their dicts later) and prove it serializes.
            frozen_json = dumps(payload)
            frozen = json.loads(frozen_json)
            script = 'window.__APP__.receive(' + dumps(envelope('event', name, frozen)) + ')'
        except (TypeError, ValueError):
            log.error('emit: payload for %s is not JSON-serializable; dropped', name)
            return
        self._deliver(name, frozen, script)
        obs = self.observer
        if obs is not None and not self._stopped:
            try:
                obs(name, frozen)          # e.g. per-track offset memory (may emit settings.changed)
            except Exception as e:
                log.error('event observer failed: %s', type(e).__name__)

    def _deliver(self, name: str, frozen: Any, script: str) -> None:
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

    def _emit_lossy(self, name: str, payload: Any) -> None:
        with self._cond:
            if self._stopped or not self._ready:
                return          # before ready: dropped, and never part of the snapshot
            gen = self._gen
            self.emitted[name] = self.emitted.get(name, 0) + 1
        try:
            script = 'window.__APP__.receive(' + dumps(envelope('event', name, payload)) + ')'
        except (TypeError, ValueError):
            return
        with self._pcond:
            if self._pulse is not None:
                self.pulses_overwritten += 1
            self._pulse = (gen, script)
            self._pcond.notify()

    def _pulse_loop(self) -> None:
        last = 0.0
        while True:
            with self._pcond:
                while not self._stopped and self._pulse is None:
                    self._pcond.wait(1.0)
                if self._stopped:
                    return
                wait = last + 1.0 / max(1.0, self.pulse_hz) - time.monotonic()
                if wait > 0:
                    self._pcond.wait(wait)   # newer pulses may overwrite the slot meanwhile
                    continue
                gen, script = self._pulse
                self._pulse = None
            with self._cond:
                ok = self._ready and gen == self._gen and not self._stopped
                evaluate = self._evaluate
            if not ok or evaluate is None:
                continue
            last = time.monotonic()
            try:
                evaluate(script)
                self.pulses_delivered += 1
            except Exception as e:
                log.warning('pulse delivery failed: %s', type(e).__name__)
            self.pulse_eval_ms.append((time.monotonic() - last) * 1000.0)

    def pulse_stats(self) -> dict:
        d = sorted(self.pulse_eval_ms)
        pick = (lambda q: round(d[min(len(d) - 1, int(q * len(d)))], 2)) if d else (lambda q: None)
        return {'delivered': self.pulses_delivered, 'overwritten': self.pulses_overwritten,
                'eval_ms_p50': pick(0.5), 'eval_ms_p95': pick(0.95), 'eval_ms_max': d[-1] if d else None}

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
                for key in ('track', 'lyrics', 'clock', 'playback', 'app', 'sync', 'pack', 'update'):
                    if key in base:
                        data[key] = base[key]
            for event, key in EVENT_TO_STATE_KEY.items():
                if key != 'settings' and event in self._latest:
                    data[key] = self._latest[event]
            for key in ('track', 'lyrics', 'clock', 'playback', 'sync', 'pack', 'update'):
                data.setdefault(key, None)
            if not isinstance(data.get('app'), dict):
                data['app'] = dict(DEFAULT_APP_STATE)   # never null: the frozen store maps null -> ready
            if self.app_version:
                data['app'] = dict(data['app'], version=self.app_version)
            data['settings'] = dict(settings)
            self._latest['settings.changed'] = dict(settings)
            self._queue.clear()               # the snapshot supersedes anything queued
            if not self._ready:
                log.info('ready signal: page connected (generation %d)', self._gen)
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
        with self._pcond:
            self._pulse = None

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
