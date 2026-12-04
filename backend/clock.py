"""Playback clock: turns GSMTC timeline samples into `clock.sync` payloads.

Pure (no I/O, no wall clock): every call receives `now_ms` (Unix ms). Rules (DESIGN_NOTES "Clock"):

* Anchor from sample age: age = now - last_updated. 0..2 s normal, 2..30 s accepted (historical anchor),
  > 30 s: ignored if a playing clock exists (a fresh clock still extrapolates from it, clamped to duration);
  future <= 250 ms clamped to age 0; future > 250 ms rejected (receipt time used only if no clock exists).
* Error E = reported - predicted at the sample instant: |E| < 40 ignore, 40..350 slew, > 350 snap,
  E > 750 or E < -250 while playing = seek (snap).
* Samples are de-duplicated on (position, last_updated). Pause freezes (reported position is exact,
  no age extrapolation); resume snaps; rate None/<=0 -> 1.0.
* Heartbeat every 2 s. `seq` is one counter for the tracker's lifetime (never reset on track change).
* Emitted payloads are normalised to anchor_unix_ms = now (position already extrapolated).
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import PLAYING

IGNORE_MS = 40
SNAP_MS = 350
SEEK_FWD_MS = 750
SEEK_BACK_MS = 250
STALE_MS = 30_000
FUTURE_TOLERANCE_MS = 250
HEARTBEAT_MS = 2000


@dataclass
class TimelineSample:
    position_ms: int
    updated_unix_ms: int | None
    status: str
    rate: float | None = 1.0
    duration_ms: int | None = None


@dataclass
class _State:
    position_ms: float
    anchor_ms: int
    rate: float
    status: str
    uncertain: bool = False

    def at(self, t_ms: int) -> float:
        if self.status != PLAYING:
            return self.position_ms
        return self.position_ms + (t_ms - self.anchor_ms) * self.rate


def _rate(r) -> float:
    try:
        r = float(r)
    except (TypeError, ValueError):
        return 1.0
    return r if r > 0 and r == r and r < 16 else 1.0


class ClockTracker:
    def __init__(self) -> None:
        self._seq = 0
        self.track_id: str | None = None
        self._st: _State | None = None
        self._last_key: tuple | None = None
        self._last_emit_ms: int | None = None
        self._duration: int | None = None
        self.latest: dict | None = None
        self.last_decision: str = ""  # for tests / debugging

    # ------------------------------------------------------------------ public

    def reset(self, track_id: str | None) -> None:
        """New track (or none): forget state, keep seq."""
        self.track_id = track_id
        self._st = None
        self._last_key = None
        self._last_emit_ms = None
        self._duration = None
        self.latest = None

    def predicted(self, now_ms: int) -> float | None:
        return None if self._st is None else self._clamp(self._st.at(now_ms))

    def update(self, s: TimelineSample, now_ms: int) -> dict | None:
        if self.track_id is None:
            return None
        if s.duration_ms:
            self._duration = int(s.duration_ms)
        rate = _rate(s.rate)
        key = (int(s.position_ms), s.updated_unix_ms)
        dup = key == self._last_key
        self._last_key = key
        st = self._st

        if s.status != PLAYING:
            if st is None or st.status != s.status:
                if dup and st is not None and st.status == PLAYING:
                    pos = st.at(now_ms)  # player reported the status but no fresh position yet
                else:
                    pos = float(s.position_ms)  # paused position is exact: never extrapolate
                return self._set(pos, now_ms, rate, s.status, "snap", "status")
            if dup:
                return self._none("dup")
            if abs(s.position_ms - st.position_ms) >= IGNORE_MS:
                return self._set(float(s.position_ms), now_ms, rate, s.status, "snap", "seek-paused")
            return self._none("paused-small")

        # ---------------- playing
        if dup and st is not None and st.status == PLAYING:
            return self._none("dup")
        if dup and st is not None:
            # resume, but the player still reports the pause-time sample: extrapolating from its old
            # timestamp would jump forward by the pause length -> continue from the frozen position
            return self._set(st.position_ms, now_ms, rate, PLAYING, "snap", "resume-stale")

        uncertain = False
        if s.updated_unix_ms is None:
            anchor = now_ms
            uncertain = True
        else:
            age = now_ms - int(s.updated_unix_ms)
            if age < -FUTURE_TOLERANCE_MS:
                if st is not None and st.status == PLAYING:
                    return self._none("future-rejected")
                anchor, uncertain = now_ms, True
            elif age < 0:
                anchor = now_ms
            elif age > STALE_MS and st is not None:
                if st.status == PLAYING:
                    return self._none("stale-ignored")
                # resume with a stale sample (player has not refreshed the timeline yet):
                # continue from the frozen position, a fresh sample will correct it.
                return self._set(st.position_ms, now_ms, rate, PLAYING, "snap", "resume-stale", True)
            else:
                anchor = int(s.updated_unix_ms)

        pos_now = s.position_ms + (now_ms - anchor) * rate
        if st is None or st.status != PLAYING or abs(rate - st.rate) > 1e-3:
            return self._set(pos_now, now_ms, rate, PLAYING, "snap",
                             "new" if st is None else ("resume" if st.status != PLAYING else "rate"), uncertain)

        err = s.position_ms - st.at(anchor)
        if abs(err) < IGNORE_MS:
            if st.uncertain and not uncertain:
                st.uncertain = False
            return self._none("small")
        if err > SEEK_FWD_MS or err < -SEEK_BACK_MS:
            return self._set(pos_now, now_ms, rate, PLAYING, "snap", "seek", uncertain)
        if abs(err) > SNAP_MS:
            return self._set(pos_now, now_ms, rate, PLAYING, "snap", "error", uncertain)
        return self._set(pos_now, now_ms, rate, PLAYING, "slew", "slew", uncertain)

    def heartbeat(self, now_ms: int) -> dict | None:
        if self._st is None or self.track_id is None:
            return None
        if self._last_emit_ms is not None and now_ms - self._last_emit_ms < HEARTBEAT_MS:
            return None
        st = self._st
        return self._set(st.at(now_ms), now_ms, st.rate, st.status, "slew", "heartbeat", st.uncertain)

    # ------------------------------------------------------------------ internals

    def _clamp(self, pos: float) -> float:
        pos = max(0.0, pos)
        if self._duration:
            pos = min(pos, float(self._duration))
        return pos

    def _none(self, why: str) -> None:
        self.last_decision = why
        return None

    def _set(self, pos: float, now_ms: int, rate: float, status: str, kind: str, why: str,
             uncertain: bool = False) -> dict:
        pos = self._clamp(pos)
        self._st = _State(pos, int(now_ms), rate, status, uncertain)
        self._seq += 1
        self._last_emit_ms = int(now_ms)
        self.last_decision = why
        self.latest = {
            "track_id": self.track_id,
            "position_ms": int(round(pos)),
            "anchor_unix_ms": int(now_ms),
            "rate": float(rate),
            "status": status,
            "seq": self._seq,
            "kind": kind,
        }
        return dict(self.latest)
