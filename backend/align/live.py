"""Live runner of the global aligner inside AutoSync (one instance per AutoSync, reset per track generation).

STARLYRICS_ALIGN = on (default) | shadow | off
  shadow: features are accumulated from the Demucs envelopes AutoSync already computes (no extra GPU
          work), the aligner runs after each window, results are only logged (+ kept in `history`).
  on:     the aligner's offset for the segment at the current playback position drives `sync.auto`; the
          legacy per-line method stays as fallback while the aligner has no lock. Demucs gets sparse after a lock.
  off:    nothing.

Generation ids: every track switch bumps `gen`; windows / results for an older generation are dropped.
"""

from __future__ import annotations

import logging
import os
import time

import numpy as np

from .engine import AlignResult, Params, align, provisional
from .features import FeatureTrack
from .template import build_template

log = logging.getLogger("starlyrics.backend.align")

MODES = ("shadow", "on", "off")
MIN_COVER_S = 12.0          # first estimate once this much audio of the track is known
SPARSE_EVERY_S = 30.0       # 'on' + locked: re-check cadence
SPARSE_WINDOW_S = 12.0
HISTORY = 50
ALT_MIN_COVER_S = 30.0    # alternatives are scored only with this much audio
ALT_EVERY = 2             # ... on every 2nd run
ALT_Z_MARGIN = 1.5        # decoy z margin over the shown version
ALT_CONFIRM = 2           # consecutive checks before switching
HOLD_S = 0.15            # a held lock follows its segment while the estimate stays this close
PROVISIONAL = False       # run-to-run agreement rule (superseded by the SPRT provisional state)


def mode_from_env() -> str:
    m = (os.environ.get("STARLYRICS_ALIGN") or "on").strip().lower()
    return m if m in MODES else "on"


class AlignLive:
    def __init__(self, mode: str | None = None, params: Params | None = None):
        self.mode = mode or mode_from_env()
        self.params = params or Params()
        self.gen = 0
        self.tid: str | None = None
        self.track: FeatureTrack | None = None
        self.template = None
        self.media_duration_s: float | None = None
        self.lrc_duration_s: float | None = None
        self.result: AlignResult | None = None
        self.locked_once = False
        self._prov = None
        self._held = None
        self.alts: list = []
        self._alt_runs = 0
        self._alt_streak = (None, 0)
        self.switch_request = None
        self.history: list[dict] = []

    @property
    def active(self) -> bool:
        return self.mode != "off"

    def reset(self, gen: int, info: dict | None) -> None:
        hints = (info or {}).get("hints") or {}
        keep = (bool(info) and info.get("track_id") == self.tid and bool(hints.get("switched"))
                and self.track is not None)
        self.gen = gen
        self.tid = (info or {}).get("track_id")
        self.result = None
        self.locked_once = False
        self._prov = None
        self._held = None
        if keep:  # same media, other lyrics version: the captured features stay valid
            self.track.gen = gen
        else:
            self.track = FeatureTrack(gen)
        self.template = None
        self.alts = []
        self._alt_runs = 0
        self._alt_streak = (None, 0)
        self.switch_request = None
        for alt in (hints.get("alternatives") or [])[:3]:
            try:
                lines = [l for l in (alt.get("lines") or []) if isinstance(l.get("start_ms"), int)]
                if len(lines) >= 4:
                    self.alts.append((alt, build_template(lines)))
            except Exception as e:
                log.debug("alternative template failed: %s", type(e).__name__)
        starts = (info or {}).get("starts_ms")
        if starts and len(starts) >= 2:
            try:
                self.template = build_template(starts_ms=starts, ends_ms=info.get("ends_ms"),
                                               texts=info.get("texts"), word_starts_ms=info.get("word_starts_ms"))
            except Exception as e:
                log.warning("align template failed: %s", type(e).__name__)
        md = (info or {}).get("media_duration_ms")
        self.media_duration_s = md / 1000 if md else None
        ld = ((info or {}).get("hints") or {}).get("lrc_duration_ms")
        self.lrc_duration_s = ld / 1000 if ld else None

    def add_window(self, gen: int, vocal_db: np.ndarray, onset: np.ndarray | None, media_start_s: float,
                   phon: np.ndarray | None = None) -> bool:
        if not self.active or gen != self.gen or self.track is None or vocal_db is None or vocal_db.size == 0:
            return False
        self.track.write(media_start_s, vocal_db, onset)
        if phon is not None:
            self.track.write_phon(media_start_s, phon)
        return True

    def run(self, gen: int, media_now_s: float | None = None, legacy: dict | None = None) -> AlignResult | None:
        if not self.active or gen != self.gen or self.template is None or self.track is None:
            return None
        if self.track.covered_s < MIN_COVER_S:
            return None
        try:
            res = align(self.track.feats(), template=self.template, media_duration_s=self.media_duration_s,
                        lrc_duration_s=self.lrc_duration_s, params=self.params)
        except Exception as e:
            log.warning("align failed: %s", type(e).__name__)
            log.debug("align failure detail", exc_info=True)
            return None
        if gen != self.gen:  # track switched meanwhile: stale
            return None
        if PROVISIONAL:
            self._prov = provisional(res, self._prov)
        self._hold(res)
        try:
            self._check_alternatives(res, gen)
        except Exception as e:
            log.warning("alternative scoring failed: %s", type(e).__name__)
        self.result = res
        self.locked_once |= res.ok
        self.updated = time.monotonic()
        cur = res.segment_at_media(media_now_s) if (media_now_s is not None and res.ok) else None
        rec = {"t": round(time.time(), 1), "gen": gen, "media_s": None if media_now_s is None else round(media_now_s, 1),
               **res.summary(), "offset_now_ms": None if cur is None else int(round(cur.offset_at(
                   (media_now_s or 0) - cur.a) * 1000)),
               "legacy": legacy}
        self.history.append(rec)
        del self.history[:-HISTORY]
        segs = " ".join(f"[{s['lines'][0]}-{s['lines'][1]} {s['offset_ms']:+d}ms r{s['rate']} c{s['conf']:.2f} "
                        f"n{s['n_obs']}]" for s in rec["segments"][:4])
        log.info("align[%s] gen=%d cov=%.0fs %s conf=%.2f now=%s %s del=%d %.0fms | legacy=%s",
                 self.mode, gen, res.covered_s, res.reason, res.conf, rec["offset_now_ms"], segs,
                 rec["deleted"], res.elapsed_ms,
                 None if not legacy else f"{legacy.get('state')} {legacy.get('offset_ms'):+d}ms")
        return res

    def _check_alternatives(self, res: AlignResult, gen: int) -> None:
        """Version choice by the audio: while the shown LRC has no lock, score the other timing clusters of
        the same song (lookup hints `alternatives`) on the same captured features. Request a switch only when
        an alternative LOCKS (SPRT + decoy) while the shown one does not, its best segment beats the shown
        one's decoy z by >= ALT_Z_MARGIN, and that holds on ALT_CONFIRM consecutive checks."""
        self.switch_request = None
        if not self.alts or res.ok or self.track is None or self.track.covered_s < ALT_MIN_COVER_S:
            return
        self._alt_runs += 1
        if self._alt_runs % ALT_EVERY:
            return
        feats = self.track.feats()
        main_z = max((sg.z for sg in res.segments if sg.n_obs >= 2), default=0.0)
        best = None
        for alt, tpl in self.alts:
            ld = (alt.get("lrc_duration_ms") or 0) / 1000 or None
            r = align(feats, template=tpl, media_duration_s=self.media_duration_s, lrc_duration_s=ld,
                      params=self.params)
            if gen != self.gen:
                return
            z = max((sg.z for sg in r.segments if sg.locked), default=None)
            log.info("align[%s] alternative #%s: %s z=%s (shown z=%.2f)", self.mode, alt.get("lrclib_id"),
                     r.reason, None if z is None else round(z, 2), main_z)
            if r.ok and z is not None and z >= main_z + ALT_Z_MARGIN and (best is None or z > best[1]):
                best = (alt, z)
        if best is None:
            self._alt_streak = (None, 0)
            return
        aid = best[0].get("lrclib_id")
        n = self._alt_streak[1] + 1 if self._alt_streak[0] == aid else 1
        self._alt_streak = (aid, n)
        if n >= ALT_CONFIRM:
            self.switch_request = best[0]
            self._alt_streak = (None, 0)

    def _hold(self, res: AlignResult) -> None:
        """Lock hysteresis: a locked hypothesis (offset at t=0, rate) stays locked on later runs while the
        segment carrying it is still the engine's estimate (within HOLD_S) and its SPRT is not rejected;
        the decoy/SPRT statistics fluctuate around their thresholds as audio arrives."""
        for sg in res.segments:
            if sg.locked:
                self._held = (sg.a - sg.b * sg.tm, sg.b)
                return
        if self._held is None:
            return
        for sg in res.segments:
            if (abs(sg.a - sg.b * sg.tm - self._held[0]) <= HOLD_S and abs(sg.b - self._held[1]) < 1e-6
                    and sg.n_obs >= 2):
                if sg.sprt == "rejected":
                    self._held = None
                    return
                sg.locked_by = "locked"
                res.ok, res.reason = True, "held"
                return

    def offset_now(self, media_now_s: float) -> tuple[int, float, int, str] | None:
        """(offset_ms, confidence, lines, state) for the playback position: the locked segment there, else a
        provisional one (A7 `provisional`), else None (nothing trustworthy -> caller shows measuring / 0)."""
        res = self.result
        if res is None:
            return None
        s = res.segment_at_media(media_now_s)
        state = "locked"
        if s is None:
            s = res.segment_at_media(media_now_s, provisional=True)
            state = "provisional"
        if s is None:
            return None
        return int(round(s.offset_at(media_now_s - s.a) * 1000)), round(float(s.conf), 3), int(s.n_obs), state

    def agrees_with(self, offset_ms: int, media_now_s: float, tol_ms: int = 250) -> bool:
        """The engine's own best estimate (not rejected by its SPRT, >= 3 captured lines) is within tol_ms
        of an offset measured by the phrase-onset estimator (legacy): two independent measurements agree."""
        res = self.result
        if res is None:
            return False
        segs = [sg for sg in res.segments if sg.n_obs >= 3 and sg.sprt != "rejected"]
        if not segs:
            return False
        sg = max(segs, key=lambda x: x.n_obs)
        return abs(sg.offset_at(media_now_s - sg.a) * 1000 - offset_ms) <= tol_ms

    def sparse(self) -> bool:
        """'on' mode: while the newest result is locked, Demucs only every SPARSE_EVERY_S on a short window;
        back to the dense cadence as soon as the lock is lost (edit / seek into unknown audio)."""
        return self.mode == "on" and self.result is not None and self.result.ok
