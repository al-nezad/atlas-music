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


# A8 alignment cache: bump when the engine, features or models change in a way that moves offsets
ALIGNER_VERSION = "eng3+htdemucs+w2v2b960h"
CACHE_DROP_COVER_S = 60.0   # a cached offset the engine cannot confirm after this much audio is dropped
CACHE_AGREE_S = 0.25


def align_cache_key(lrclib_id, lines: list, media_duration_ms) -> str:
    """LRCLIB id + lyrics content hash (line starts + texts) + media duration bucket (3 s) + aligner version."""
    import hashlib
    h = hashlib.sha1()
    for l in lines:
        h.update((f"{l.get('start_ms')}|{l.get('text') or ''}" + chr(10)).encode("utf-8", "surrogatepass"))
    bucket = "na" if not media_duration_ms else str(int(round(media_duration_ms / 3000)))
    return f"align|{lrclib_id}|{h.hexdigest()[:16]}|{bucket}|{ALIGNER_VERSION}"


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
        self.cached = None
        self.stored_sig = None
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
        self.params.prior_center_s = None  # A9 prior is per track (set again by the intro gate)
        self.result = None
        self.locked_once = False
        self._prov = None
        self._held = None
        self._held_prov = None
        if keep:  # same media, other lyrics version: the captured features stay valid
            self.track.gen = gen
        else:
            self.track = FeatureTrack(gen)
        self.template = None
        self.cached = None
        rec = (info or {}).get("align_cached")
        if isinstance(rec, dict) and rec.get("segments"):
            self.cached = rec
        self.stored_sig = None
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
        self._verify_cache(res)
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
            self._hold_provisional(res)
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

    def _hold_provisional(self, res: AlignResult) -> None:
        """Same hysteresis for the provisional state (live v1.0.6: provisional and the duration-gap estimate
        alternated every run, a visible 1-2 s jump each time)."""
        for sg in res.segments:
            if sg.locked_by == "provisional":
                self._held_prov = (sg.a - sg.b * sg.tm, sg.b)
                return
        hp = getattr(self, "_held_prov", None)
        if hp is None:
            return
        for sg in res.segments:
            if (abs(sg.a - sg.b * sg.tm - hp[0]) <= HOLD_S and abs(sg.b - hp[1]) < 1e-6 and sg.n_obs >= 2):
                if sg.sprt == "rejected":
                    self._held_prov = None
                    return
                sg.locked_by = "provisional"
                res.provisional = True
                return

    def cached_offset(self, media_now_s: float) -> int | None:
        rec = self.cached
        if not rec:
            return None
        segs = rec["segments"]
        best = segs[0]
        for sg in segs:
            if sg["t0"] + sg["a"] + sg["b"] * (sg["t0"] - sg["tm"]) - 1.0 <= media_now_s:
                best = sg
        t_lyr = media_now_s - best["a"]
        return int(round((best["a"] + best["b"] * (t_lyr - best["tm"])) * 1000))

    def cache_record(self) -> tuple | None:
        """(signature, record) of the current lock for the A8 cache, or None."""
        res = self.result
        if res is None or not res.ok:
            return None
        segs = [sg for sg in res.segments if sg.locked]
        if not segs:
            return None
        rec = {"v": 1, "offset_ms": int(round(segs[0].offset_at(segs[0].lyr_t0) * 1000)),
               "confidence": round(float(max(sg.conf for sg in segs)), 3),
               "segments": [{"t0": round(sg.lyr_t0, 3), "t1": round(sg.lyr_t1, 3), "a": round(sg.a, 4),
                             "b": round(sg.b, 5), "tm": round(sg.tm, 3)} for sg in segs[:16]]}
        sig = tuple(int(round(sg.a * 20)) for sg in segs)  # 50 ms resolution
        return sig, rec

    def _verify_cache(self, res: AlignResult) -> None:
        """Cached offsets are shown immediately (provisional) and verified by the live engine: an engine lock
        replaces them; a confident engine estimate elsewhere, or no support after CACHE_DROP_COVER_S of
        audio, drops them (then measuring / 0)."""
        if self.cached is None:
            return
        if res.ok:
            self.cached = None
            return
        if self.track is not None and self.track.covered_s >= CACHE_DROP_COVER_S:
            segs = [sg for sg in res.segments if sg.n_obs >= 3 and sg.sprt != "rejected"]
            ok = False
            for sg in segs:
                c = self.cached_offset(sg.media_t0 + 1.0)
                if c is not None and abs(sg.offset_at(sg.lyr_t0) * 1000 - c) <= CACHE_AGREE_S * 1000:
                    ok = True
            if not ok:
                log.info("align: cached offset not confirmed by %.0f s of audio: dropped", self.track.covered_s)
                self.cached = None

    def offset_now(self, media_now_s: float) -> tuple[int, float, int, str] | None:
        """(offset_ms, confidence, lines, state) for the playback position: the locked segment there, else a
        provisional one (A7 `provisional`), else the A8 cached offset (provisional), else None (nothing
        trustworthy -> caller shows measuring / 0)."""
        res = self.result
        if res is None:
            c = self.cached_offset(media_now_s)
            if c is not None:
                return c, float(self.cached.get("confidence", 0.5)), 0, "provisional"
            return None
        s = res.segment_at_media(media_now_s)
        state = "locked"
        if s is None:
            s = res.segment_at_media(media_now_s, provisional=True)
            state = "provisional"
        if s is None:
            c = self.cached_offset(media_now_s)
            if c is not None:
                return c, float(self.cached.get("confidence", 0.5)), 0, "provisional"
            return None
        return int(round(s.offset_at(media_now_s - s.a) * 1000)), round(float(s.conf), 3), int(s.n_obs), state

    def line1_phon_best(self, lo_s: float, hi_s: float) -> tuple[float, float] | None:
        """(z, offset) of the best phonetic match of lines 1-2 for offsets in [lo_s, hi_s]; None if unknown."""
        best = None
        for o in np.arange(lo_s, hi_s + 1e-9, 0.25):
            z = self.line1_phon_z(float(o))
            if z is not None and (best is None or z > best[0]):
                best = (z, float(o))
        return best

    def line1_phon_z(self, offset_s: float) -> float | None:
        """A9: does the first sung text match lines 1-2 at this offset? Robust z of their phonetic score at
        the offset (+-0.3 s) against all offsets in -20..+30 s; None without phonetic posteriors."""
        if self.template is None or self.track is None or self.track.phon is None:
            return None
        from .engine import _Evidence
        from .features import prepare
        try:
            dg = np.arange(-20.0, 30.0, 0.05)
            key = (self.track.writes, id(self.template))
            if getattr(self, "_l1_cache", (None,))[0] != key:
                ev = _Evidence(prepare(self.track.feats()), self.params)
                ev.phon_setup(self.template)
                if getattr(ev, "PC", None) is None:
                    return None
                k = min(2, self.template.n)
                ph = ev.phon_term(np.arange(k), self.template.starts[:k], self.template.sung_end[:k],
                                  np.broadcast_to(dg, (k, dg.size))).sum(axis=0)
                self._l1_cache = (key, ph)
            ph = self._l1_cache[1]
            j = int(np.argmin(np.abs(dg - offset_s)))
            known = ph != 0.0  # offsets whose words fall on captured posteriors
            if known.sum() < 100 or not known[max(0, j - 6):j + 7].any():
                return None  # not enough captured audio to judge yet
            vals = ph[known]
            med = float(np.median(vals))
            mad = max(float(np.median(np.abs(vals - med))) * 1.4826, 0.05)
            return float((ph[max(0, j - 6):j + 7].max() - med) / mad)
        except Exception as e:
            log.debug("line-1 phonetic check failed: %s", type(e).__name__)
            return None

    def set_prior(self, center_s: float, sigma_s: float) -> None:
        """A9: Gaussian prior on the offset (vocal onset / duration gap) for the aligner."""
        self.params.prior_center_s = float(center_s)
        self.params.prior_sigma_s = float(sigma_s)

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
