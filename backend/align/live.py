"""Live runner of the global aligner inside AutoSync (one instance per AutoSync, reset per track generation).

STARLYRICS_ALIGN = shadow (default) | on | off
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
PROVISIONAL = True        # early lock from run-to-run agreement (engine.provisional)


def mode_from_env() -> str:
    m = (os.environ.get("STARLYRICS_ALIGN") or "shadow").strip().lower()
    return m if m in MODES else "shadow"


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
        self.history: list[dict] = []

    @property
    def active(self) -> bool:
        return self.mode != "off"

    def reset(self, gen: int, info: dict | None) -> None:
        self.gen = gen
        self.tid = (info or {}).get("track_id")
        self.result = None
        self.locked_once = False
        self._prov = None
        self.track = FeatureTrack(gen)
        self.template = None
        starts = (info or {}).get("starts_ms")
        if starts and len(starts) >= 2:
            try:
                self.template = build_template(starts_ms=starts, ends_ms=info.get("ends_ms"),
                                               texts=info.get("texts"))
            except Exception as e:
                log.warning("align template failed: %s", type(e).__name__)
        md = (info or {}).get("media_duration_ms")
        self.media_duration_s = md / 1000 if md else None
        ld = ((info or {}).get("hints") or {}).get("lrc_duration_ms")
        self.lrc_duration_s = ld / 1000 if ld else None

    def add_window(self, gen: int, vocal_db: np.ndarray, onset: np.ndarray | None, media_start_s: float) -> bool:
        if not self.active or gen != self.gen or self.track is None or vocal_db is None or vocal_db.size == 0:
            return False
        self.track.write(media_start_s, vocal_db, onset)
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
        self.result = res
        self.locked_once |= res.ok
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

    def offset_now(self, media_now_s: float) -> tuple[int, float, int] | None:
        """(offset_ms, confidence, lines) of the locked segment at the playback position, or None."""
        res = self.result
        if res is None or not res.ok:
            return None
        s = res.segment_at_media(media_now_s)
        if s is None:
            return None
        return int(round(s.offset_at(media_now_s - s.a) * 1000)), round(float(s.conf), 3), int(s.n_obs)

    def sparse(self) -> bool:
        """'on' mode: once locked, Demucs only every SPARSE_EVERY_S on a short window."""
        return self.mode == "on" and self.locked_once
