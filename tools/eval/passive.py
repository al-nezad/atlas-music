"""B3 passive mode: watch what the USER plays; never open, close, skip, pause or touch any app or tab.

  python -m tools.eval.passive            # runs until .eval/results/STOP_PASSIVE exists (or Ctrl+C)

One long-lived real LyricsService (real GSMTC session selection, real AutoSync / aligner, CachedClient for
LRCLIB, own cache dir) with a recording emit. For every track the user plays, a capture process
(tools.eval.capture_proc: loopback in memory only, features + phon_post once .eval/PHON_ON exists) records
from the track's first playing clock until the track changes or the first discontinuity (pause / seek /
snap). Segments >= MIN_SCORE_S are kept. Case ids are tagged `__user`; rows go to .eval/results/live.jsonl
(same schema as the active harness) plus a .clock.json sidecar per case.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time

from tools.eval.live import (EVAL_DIR, FEAT_DIR, RESULTS, CaptureClient, append_row, keep_awake, media_at,
                             now_ms, thash, _git_head)
from tools.eval.lrc import CachedClient

STOP = RESULTS / "STOP_PASSIVE"
MIN_SCORE_S = 60.0
MAX_CASE_S = 600.0


def kind_of(title: str, artist: str) -> str:
    t = title.casefold()
    if re.search(r"official (music )?video|\(video\)|\bmv\b|music video", t):
        return "mv"
    if artist.endswith(" - Topic") or re.search(r"official audio|\baudio\b|lyric", t):
        return "audio"
    return "unknown"


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:50]


class Passive:
    def __init__(self):
        self.events: list = []
        self.lock = threading.Lock()
        self.cur = None  # {"tid", "track", "t_start", "cap", "runs0"}
        self.spare = None  # (CaptureClient, started_at)
        self.svc = None

    def emit(self, name, payload):
        with self.lock:
            self.events.append((now_ms(), name, payload))

    def evs(self):
        with self.lock:
            return list(self.events)

    # A warm spare capture process is always running, so a new track's capture covers its first seconds
    # (starting a capture process takes ~10 s). Spares are recycled after SPARE_MAX_S (memory: in-RAM audio).
    SPARE_MAX_S = 300.0

    def _spare_loop(self):
        while not STOP.exists():
            with self.lock:
                sp = self.spare
            if sp is None or time.time() - sp[1] > self.SPARE_MAX_S:
                cap = CaptureClient()
                try:
                    cap.start()
                    new = (cap, time.time())
                except Exception as e:
                    print(f"spare capture start failed: {e}", flush=True)
                    new = None
                with self.lock:
                    old, self.spare = self.spare, new
                if old is not None:
                    try:
                        old[0].abort()
                    except Exception:
                        pass
            time.sleep(1.0)
        with self.lock:
            sp, self.spare = self.spare, None
        if sp is not None:
            sp[0].abort()

    def start_case(self, tid, track, t_start):
        with self.lock:
            sp, self.spare = self.spare, None  # the spare loop starts a replacement within ~1 s
        if sp is not None:
            cap = sp[0]
        else:
            cap = CaptureClient()
            try:
                cap.start()
            except Exception as e:
                print(f"capture start failed: {e}", flush=True)
                return
        a = getattr(self.svc, "_autosync", None)
        self.cur = {"tid": tid, "track": track, "t_start": t_start, "cap": cap,
                    "runs0": len(getattr(a, "runs", []) or []), "coarse0": len(getattr(a, "coarse", []) or [])}
        print(f"[{time.strftime('%H:%M:%S')}] capture start: {track.get('title')!r} ({track.get('artist')!r})", flush=True)

    def end_case(self, t_stop, reason):
        """Detach the running case synchronously, finish it (features: ~10 s) on a worker thread so the next
        track's case starts immediately (a blocking finish made every capture start ~10 s late)."""
        c, self.cur = self.cur, None
        if c is None:
            return
        try:
            a = self.svc._autosync
            c["runs_snap"] = list(a.runs)[c["runs0"]:][-30:]
            c["coarse_snap"] = list(a.coarse)[c["coarse0"]:]
        except Exception:
            pass
        th = threading.Thread(target=self._finish_case, args=(c, t_stop, reason), daemon=False)
        th.start()
        self._finishers = [t for t in getattr(self, "_finishers", []) if t.is_alive()] + [th]

    def _finish_case(self, c, t_stop, reason):
        tid, track = c["tid"], c["track"]
        dur_s = (t_stop - c["t_start"]) / 1000
        title, artist = track.get("title") or "", track.get("artist") or ""
        case = f"{slug(artist + '_' + title)}__user__{hashlib.sha1(tid.encode()).hexdigest()[:8]}"
        evs = self.evs()
        clocks = [p for (_, n, p) in evs if n == "clock.sync" and p and p["track_id"] == tid]
        lyr = [p for (_, n, p) in evs if n == "lyrics.loaded" and p and p["track_id"] == tid]
        final = next((p for p in reversed(lyr) if p["status"] != "loading"), None)
        match = (final or {}).get("match") or {}
        row = {"case": case, "kind": kind_of(title, artist), "passive": True, "end_reason": reason,
               "song": {"artist": match.get("artist") or artist, "title": match.get("title") or title},
               "video": {"id": None, "title": title, "channel": artist,
                         "length_s": round((track.get("duration_ms") or 0) / 1000)},
               "gsmtc": {k: track.get(k) for k in ("title", "artist", "duration_ms", "source_app")},
               "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(c["t_start"] / 1000)),
               "git_head": _git_head(), "segment_s": round(dur_s, 1), "status": "error"}
        if dur_s < MIN_SCORE_S:
            c["cap"].abort()
            row["status"] = "too_short"
            append_row(row)
            print(f"  {case}: too short ({dur_s:.0f} s, {reason})", flush=True)
            return
        t_ly = next((w for (w, n, p) in evs if n == "lyrics.loaded" and p and p["track_id"] == tid
                     and p["status"] != "loading"), None)
        row["lyrics"] = {"status": final["status"], "match": final.get("match"),
                         "lines": [[l.get("start_ms"), l.get("end_ms"), thash(l.get("text", "")),
                                    len(l.get("words") or [])] for l in final["lines"]],
                         "t_media_ms": media_at(clocks, tid, t_ly) if t_ly else None} if final else {"status": None}
        syncs = [dict({k: v for k, v in p.items() if k != "track_id"}, wall=round(w),
                      media_ms=media_at(clocks, tid, w), conf=p.get("confidence"))
                 for (w, n, p) in evs if n == "sync.auto" and p and p["track_id"] == tid and w <= t_stop]
        row["sync"] = syncs
        locked = [s for s in syncs if s["state"] == "locked"]
        row["auto_final"] = syncs[-1] if syncs else None
        row["first_lock_media_ms"] = locked[0]["media_ms"] if locked else None
        prov = [s for s in syncs if s["state"] == "provisional"]
        row["first_provisional_media_ms"] = prov[0]["media_ms"] if prov else None
        row["snaps"] = sum(1 for cl in clocks if cl.get("kind") == "snap")
        try:
            a = self.svc._autosync
            row["autosync_runs"] = c.get("runs_snap", [])
            row["autosync_coarse"] = c.get("coarse_snap", [])
            al = getattr(a, "_align", None)
            row["align_mode"] = getattr(al, "mode", None) if al is not None else "absent"
        except Exception:
            pass
        res = c["cap"].finish(case, tid, c["t_start"], t_stop, clocks)
        row["capture_gaps"] = res.get("gaps")
        row["capture_segments"] = res.get("segments")
        row["capture"] = {"seconds": res.get("seconds"), "sr": res.get("sr"), "t0_media_ms": res.get("t0_media_ms")}
        FEAT_DIR.mkdir(parents=True, exist_ok=True)
        side = {"case": case, "track_id": tid, "sr": res.get("sr"),
                "slice_first_sample_wall_ms": res.get("slice_first_sample_wall_ms"),
                "t_title_wall_ms": c["t_start"], "t_stop_wall_ms": t_stop, "segments": res.get("segments"),
                "callbacks": res.get("callbacks"),
                "clock_events": [dict(p, recv_wall_ms=round(w, 1)) for (w, n, p) in evs
                                 if n == "clock.sync" and p and p["track_id"] == tid],
                "track_events": [{"recv_wall_ms": round(w, 1), "track_id": (p or {}).get("track_id"),
                                  "title": (p or {}).get("title"), "duration_ms": (p or {}).get("duration_ms")}
                                 for (w, n, p) in evs if n == "track.changed"]}
        (FEAT_DIR / f"{case}.clock.json").write_text(json.dumps(side), encoding="utf-8")
        if res.get("ok"):
            row["features"] = f"{case}.npz"
            row["status"] = "ok"
        else:
            row["status"] = "short_capture"
            row["capture_error"] = res.get("error")
        append_row(row)
        af = row.get("auto_final") or {}
        print(f"  {case}: {row['status']} {dur_s:.0f} s ({reason}) lyrics={row['lyrics'].get('status')} "
              f"auto={af.get('offset_ms')} {af.get('state')} align_mode={row.get('align_mode')}", flush=True)
        # drop old events of finished tracks (memory)
        with self.lock:
            self.events = [e for e in self.events if not (e[2] and e[2].get("track_id") == tid)]

    def run(self):
        from backend.service import LyricsService
        cache_dir = EVAL_DIR / "svc_cache" / "passive"
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.svc = LyricsService(self.emit, cache_dir, client=CachedClient())
        self.svc.start()
        threading.Thread(target=self._spare_loop, name="spare-capture", daemon=True).start()
        time.sleep(15)  # let the first spare come up before the first case
        seen_ok = set()
        try:
            while not STOP.exists():
                keep_awake(True)
                evs = self.evs()
                tracks = [p for (_, n, p) in evs if n == "track.changed" and p]
                cur_track = tracks[-1] if tracks else None
                if self.cur is not None:
                    tid = self.cur["tid"]
                    t0 = self.cur["t_start"]
                    # end on: track change, nothing playing, pause, seek/snap after start, or max length
                    later = [(w, n, p) for (w, n, p) in evs if w > t0 + 1500]
                    stop = None
                    for (w, n, p) in later:
                        if n == "track.changed" and (p is None or p.get("track_id") != tid):
                            stop = (w, "track_change")
                            break
                        if n == "clock.sync" and p and p["track_id"] == tid and (
                                p.get("status") != "playing" or p.get("kind") == "snap"):
                            stop = (w, "pause_or_seek" if p.get("status") == "playing" else p.get("status"))
                            break
                    if stop is None and now_ms() - t0 > MAX_CASE_S * 1000:
                        stop = (now_ms(), "max_length")
                    if stop:
                        self.end_case(stop[0], stop[1])
                        continue
                elif cur_track is not None:
                    tid = cur_track["track_id"]
                    playing = [(w, p) for (w, n, p) in evs if n == "clock.sync" and p and p["track_id"] == tid
                               and p.get("status") == "playing"]
                    if playing:
                        # start from the newest playing clock: a resume after an ended segment starts a new case
                        w_last = playing[-1][0]
                        key = (tid, round(playing[-1][1].get("seq", 0)))
                        if key not in seen_ok:
                            seen_ok.add(key)
                            self.start_case(tid, cur_track, max(w_last, now_ms() - 500))
                time.sleep(0.5)
        finally:
            if self.cur is not None:
                self.end_case(now_ms(), "stopped")
            for th in getattr(self, "_finishers", []):
                th.join(timeout=180)
            self.svc.stop()


def main():
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    RESULTS.mkdir(parents=True, exist_ok=True)
    Passive().run()


if __name__ == "__main__":
    main()
