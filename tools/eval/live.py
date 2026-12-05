"""B3 live harness: plays YouTube videos in a separate Edge profile and runs the real backend headless.

  python -m tools.eval.live case --spec '<json>'     # one case (called by the driver in a subprocess)
  python -m tools.eval.live smoke                    # 3-song smoke test (audio + MV + one repeat)
  python -m tools.eval.live run [--until 14:00] [--max-pairs N]

Per case: pause other playing GSMTC sessions (never closes or resumes them) -> launch Edge
(--user-data-dir=.eval/edge-profile, autoplay without gesture, new window) -> LyricsService (real GSMTC,
real AutoSync, CachedClient for LRCLIB, fresh cache dir) with a recording emit -> own in-memory WASAPI
loopback capture -> wait for GSMTC to report the expected video title (ads have other titles) ->
CAPTURE_S of playback -> stop -> close only our Edge (processes whose command line contains our profile
dir) -> Demucs features to .eval/features/<case>.npz (no raw audio on disk) -> one JSONL row.
Never stores lyric text: lines are stored as start/end ms + short hash of the normalized text.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import datetime as dt
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

from tools.eval.lrc import EVAL_DIR, ROOT, CachedClient, throttle_wait

RESULTS = EVAL_DIR / "results"
LIVE_JSONL = RESULTS / "live.jsonl"
FEAT_DIR = EVAL_DIR / "features"
PROFILE = EVAL_DIR / "edge-profile"
STOP_FLAG = RESULTS / "STOP_LIVE"
YT_LOCK = EVAL_DIR / "yt_throttle.lock"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
EDGE_FLAGS = ["--autoplay-policy=no-user-gesture-required", "--new-window", "--no-first-run",
              "--no-default-browser-check", "--hide-crash-restore-bubble", "--disable-features=Translate",
              "--disable-background-media-suspend"]
CAPTURE_S = 100.0
TITLE_WAIT_S = 75.0
CASE_TIMEOUT_S = 330
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001


def keep_awake(on: bool = True) -> None:
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:
        pass


def now_ms() -> float:
    return time.time() * 1000.0


def thash(text: str) -> str:
    from backend.normalize import norm
    return hashlib.sha1(norm(text).encode("utf-8")).hexdigest()[:12]


# ====================================================================== YouTube search

def yt_search(query: str) -> list[dict]:
    """[{id, title, channel, length_s}] from the YouTube results page (cached, <= 1 req / 5 s)."""
    import requests
    cache = EVAL_DIR / "yt_cache"
    cache.mkdir(parents=True, exist_ok=True)
    cp = cache / (hashlib.sha1(query.encode("utf-8")).hexdigest() + ".json")
    if cp.exists():
        return json.loads(cp.read_text(encoding="utf-8"))
    throttle_wait(YT_LOCK, 5.0)
    r = requests.get("https://www.youtube.com/results", params={"search_query": query},
                     headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=20)
    r.raise_for_status()
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", r.text)
    out = []
    if m:
        def walk(o):
            if isinstance(o, dict):
                if "videoRenderer" in o:
                    yield o["videoRenderer"]
                for v in o.values():
                    yield from walk(v)
            elif isinstance(o, list):
                for v in o:
                    yield from walk(v)
        for v in walk(json.loads(m.group(1))):
            try:
                ln = v.get("lengthText", {}).get("simpleText")
                if not ln:
                    continue  # live streams / shorts without length
                parts = [int(p) for p in ln.split(":")]
                secs = sum(p * 60 ** i for i, p in enumerate(reversed(parts)))
                out.append({"id": v["videoId"], "title": v["title"]["runs"][0]["text"],
                            "channel": (v.get("ownerText", {}).get("runs") or [{}])[0].get("text", ""),
                            "length_s": secs})
            except Exception:
                continue
    cp.write_text(json.dumps(out), encoding="utf-8")
    return out


# ====================================================================== Edge control (only ours)

def our_edge_pids() -> list[int]:
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
          "Where-Object { $_.CommandLine -like '*\\.eval\\edge-profile*' } | "
          "ForEach-Object { $_.ProcessId }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             timeout=30).stdout
    except Exception:
        return []
    return [int(x) for x in out.split() if x.strip().isdigit()]


def close_our_edge(wait_s: float = 15.0) -> int:
    """Kill only Edge processes started with our profile dir; wait until they are gone (a launch into a
    dying instance is silently lost)."""
    pids = our_edge_pids()
    n = len(pids)
    t_end = time.time() + wait_s
    while pids and time.time() < t_end:
        for pid in pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        time.sleep(1.0)
        pids = our_edge_pids()
    return n


def launch_edge(video_id: str) -> subprocess.Popen:
    PROFILE.mkdir(parents=True, exist_ok=True)
    url = f"https://www.youtube.com/watch?v={video_id}"
    return subprocess.Popen([EDGE, f"--user-data-dir={PROFILE}", *EDGE_FLAGS, url])


# ====================================================================== GSMTC: pause foreign sessions

async def _pause_others(expect_none_ours: bool = True) -> list[str]:
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
    mgr = await M.request_async()
    paused = []
    for s in list(mgr.get_sessions() or []):
        try:
            if int(s.get_playback_info().playback_status) == 4:
                p = await s.try_get_media_properties_async()
                await s.try_pause_async()
                paused.append(f"{s.source_app_user_model_id}: {p.title[:50] if p else ''}")
        except OSError:
            continue
    return paused


async def _sessions():
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
    mgr = await M.request_async()
    out = []
    for s in list(mgr.get_sessions() or []):
        try:
            p = await s.try_get_media_properties_async()
            out.append({"app": s.source_app_user_model_id, "status": int(s.get_playback_info().playback_status),
                        "title": p.title if p else "", "artist": p.artist if p else ""})
        except OSError:
            continue
    return out


# ====================================================================== loopback capture (memory only)

class Capture:
    def __init__(self):
        self.chunks: list[tuple[float, np.ndarray]] = []  # (wall_ms at callback, frames x ch)
        self.sr = self.ch = None
        self.lock = threading.Lock()
        self.stream = self.pa = None

    def start(self):
        import pyaudiowpatch as pa
        p = pa.PyAudio()
        wasapi = p.get_host_api_info_by_type(pa.paWASAPI)
        spk = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
        lb = next((d for d in p.get_loopback_device_info_generator() if spk["name"] in d["name"]), None)
        if lb is None:
            p.terminate()
            raise OSError("no loopback device")
        self.ch, self.sr = max(1, int(lb["maxInputChannels"])), int(lb["defaultSampleRate"])

        def cb(data, n, ti, st):
            a = np.frombuffer(data, dtype=np.float32).reshape(-1, self.ch).copy()
            with self.lock:
                self.chunks.append((now_ms(), a))
            return (None, pa.paContinue)

        self.stream = p.open(format=pa.paFloat32, channels=self.ch, rate=self.sr, input=True,
                             input_device_index=lb["index"], frames_per_buffer=1024, stream_callback=cb)
        self.pa = p
        self.stream.start_stream()

    def stop(self):
        for fn in (getattr(self.stream, "stop_stream", None), getattr(self.stream, "close", None),
                   getattr(self.pa, "terminate", None)):
            try:
                fn and fn()
            except Exception:
                pass

    def rms_since(self, wall_ms: float) -> float:
        with self.lock:
            xs = [a for (w, a) in self.chunks if w >= wall_ms]
        if not xs:
            return 0.0
        return float(np.sqrt(np.mean(np.concatenate(xs) ** 2)))

    def segments(self) -> list[dict]:
        """Contiguous capture segments. WASAPI loopback delivers no packets while nothing plays, so a
        callback-timing jump > 250 ms means frames are missing: each segment gets its own time base
        (sample wall time = min over its callbacks of (callback wall - frames after it / sr))."""
        with self.lock:
            chunks = list(self.chunks)
        if not chunks:
            return []
        # d_k = callback wall - frames-so-far / sr; continuous audio keeps its lower envelope flat (jitter only
        # adds delay); missing frames (silence, device glitch) step it up persistently.
        ends = np.cumsum([a.shape[0] for _, a in chunks])
        d = np.array([w for w, _ in chunks]) - ends / self.sr * 1000.0
        cuts, base = [], d[0]
        k = 1
        while k < len(d):
            fut = d[k: k + 20].min()
            if fut - base > 250:
                cuts.append(k)
                base = d[k]
            else:
                base = min(base, d[k])
            k += 1
        segs, prev = [], 0
        for c in cuts + [len(chunks)]:
            segs.append(chunks[prev:c])
            prev = c
        out = []
        for seg in segs:
            sizes = np.array([a.shape[0] for _, a in seg])
            ends = np.cumsum(sizes)
            walls = np.array([w for w, _ in seg])
            t0 = float(np.min(walls - ends / self.sr * 1000.0))
            out.append({"t0": t0, "n": int(ends[-1]), "chunks": seg,
                        "first_wall": float(walls[0]), "last_wall": float(walls[-1])})
        return out

    def slice(self, w0: float, w1: float) -> tuple[np.ndarray, float, int, list]:
        """Audio between wall times from the single contiguous segment that covers most of [w0, w1];
        returns ((ch, n), wall ms of first sample, number of segment breaks, segment summary)."""
        segs = self.segments()
        if not segs:
            return np.zeros((1, 0), np.float32), w0, 0, []
        summ = [{"t0_wall": round(g["t0"], 1), "seconds": round(g["n"] / self.sr, 2),
                 "first_cb_wall": round(g["first_wall"], 1), "last_cb_wall": round(g["last_wall"], 1),
                 "n_callbacks": len(g["chunks"])} for g in segs]

        def cover(g):
            a, b = max(w0, g["t0"]), min(w1, g["t0"] + g["n"] / self.sr * 1000.0)
            return b - a
        g = max(segs, key=cover)
        allx = np.concatenate([a for _, a in g["chunks"]])
        i0 = max(0, int(round((w0 - g["t0"]) / 1000 * self.sr)))
        i1 = min(allx.shape[0], int(round((w1 - g["t0"]) / 1000 * self.sr)))
        return allx[i0:i1].T.copy(), g["t0"] + i0 / self.sr * 1000.0, len(segs) - 1, summ

    def callback_log(self) -> list:
        with self.lock:
            return [[round(w, 1), int(a.shape[0])] for w, a in self.chunks]


# ====================================================================== media time from clock events

def media_at(clocks: list[dict], track_id: str, wall_ms: float) -> float | None:
    """Media position (ms) at wall time from the newest playing clock.sync anchored at/before it."""
    best = None
    for c in clocks:
        if c.get("track_id") != track_id or c.get("status") != "playing":
            continue
        if c["anchor_unix_ms"] <= wall_ms + 1 and (best is None or c["seq"] > best["seq"]):
            best = c
    if best is None:
        return None
    return best["position_ms"] + (wall_ms - best["anchor_unix_ms"]) * float(best.get("rate") or 1.0)


# ====================================================================== one case

def title_ok(gsmtc_title: str, expected: str) -> bool:
    from difflib import SequenceMatcher
    a, b = gsmtc_title.casefold().strip(), expected.casefold().strip()
    return bool(a) and (a == b or SequenceMatcher(None, a, b).ratio() >= 0.85)


def _git_head() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                              timeout=10).stdout.strip() or None
    except Exception:
        return None


def run_case(spec: dict) -> dict:
    """spec: {case, song:{artist,title}, kind, video:{id,title,channel,length_s}, capture_s}"""
    from backend.service import LyricsService
    case = spec["case"]
    cap_s = float(spec.get("capture_s", CAPTURE_S))
    row = {"case": case, "kind": spec["kind"], "song": spec["song"], "video": spec["video"],
           "started": dt.datetime.now().isoformat(timespec="seconds"), "status": "error",
           "git_head": _git_head()}
    events: list[tuple[float, str, dict | None]] = []
    ev_lock = threading.Lock()

    def emit(name, payload):
        with ev_lock:
            events.append((now_ms(), name, payload))

    keep_awake(True)
    close_our_edge()  # leftovers of a crashed case
    row["paused_sessions"] = asyncio.run(_pause_others())
    cache_dir = EVAL_DIR / "svc_cache" / case
    cache_dir.mkdir(parents=True, exist_ok=True)
    for f in cache_dir.glob("*"):
        try:
            f.unlink()
        except OSError:
            pass
    cap = CaptureClient()
    svc = None
    t_stop = None
    try:
        cap.start()
        svc = LyricsService(emit, cache_dir, client=CachedClient())
        svc.start()
        t_launch = now_ms()
        launch_edge(spec["video"]["id"])
        # ---- wait for GSMTC (via the service's track.changed) to report the expected title, playing
        tid, t_title, seen_titles = None, None, []
        deadline = time.time() + TITLE_WAIT_S
        relaunched = False
        while time.time() < deadline:
            if not relaunched and now_ms() - t_launch > 30000:
                with ev_lock:
                    fresh = [e for e in events if e[1] == "track.changed" and e[2] and e[0] > t_launch
                             and title_ok(e[2]["title"], spec["video"]["title"])]
                if not fresh:  # launch lost (e.g. handed to a dying instance): restart our Edge once
                    relaunched = True
                    row["relaunched"] = True
                    close_our_edge()
                    launch_edge(spec["video"]["id"])
            with ev_lock:
                evs = list(events)
            tr = [e for e in evs if e[1] == "track.changed" and e[2]]
            for _, _, p in tr:
                if p["title"] not in seen_titles:
                    seen_titles.append(p["title"])
            if tr and title_ok(tr[-1][2]["title"], spec["video"]["title"]):
                cand = tr[-1][2]["track_id"]
                playing = [e for e in evs if e[1] == "clock.sync" and e[2] and e[2]["track_id"] == cand
                           and e[2]["status"] == "playing"]
                if playing:
                    tid, t_title = cand, playing[0][0]
                    break
            time.sleep(0.25)
        row["gsmtc_titles_seen"] = seen_titles[:6]
        row["title_wait_s"] = round((now_ms() - t_launch) / 1000, 1)
        if tid is None:
            row["status"] = "no_title_match"
            cap.abort()
            return row
        # ---- mute gate: loopback must carry audio while the video plays
        time.sleep(4.0)
        rms = cap.rms_since(t_title + 500)
        row["loopback_rms"] = round(rms, 6)
        if rms < 1e-4:
            row["status"] = "MUTED_CAPTURE_SILENT"
            STOP_FLAG.write_text(f"{row['started']} {case} loopback rms {rms}\n")
            return row
        # ---- play
        t_end = t_title + cap_s * 1000
        while now_ms() < t_end:
            with ev_lock:
                tr = [e for e in events if e[1] == "track.changed" and e[0] > t_title
                      and (not e[2] or e[2]["track_id"] != tid)]
            if tr:  # mid-roll ad / autoplay next video: stop the clean segment here
                t_end = min(t_end, tr[0][0])
                break
            time.sleep(0.5)
        t_stop = min(now_ms(), t_end)
    finally:
        if t_stop is None:
            try:
                cap.abort()
            except Exception:
                pass
        try:
            if svc is not None:
                svc.stop()
        except Exception:
            pass
        row["edge_closed"] = close_our_edge()
    with ev_lock:
        evs = list(events)
    # ---- summarize events (no lyric text)
    tr = [p for (_, n, p) in evs if n == "track.changed" and p and p["track_id"] == tid]
    row["gsmtc"] = {k: tr[-1].get(k) for k in ("title", "artist", "duration_ms", "source_app")} if tr else None
    clocks = [p for (_, n, p) in evs if n == "clock.sync" and p and p["track_id"] == tid]
    lyr = [p for (_, n, p) in evs if n == "lyrics.loaded" and p and p["track_id"] == tid]
    final = next((p for p in reversed(lyr) if p["status"] != "loading"), None)
    t_lyrics = next((w for (w, n, p) in evs if n == "lyrics.loaded" and p and p["track_id"] == tid
                     and p["status"] != "loading"), None)
    if final:
        row["lyrics"] = {"status": final["status"], "match": final.get("match"),
                         "lines": [[l.get("start_ms"), l.get("end_ms"), thash(l.get("text", "")),
                                    len(l.get("words") or [])] for l in final["lines"]],
                         "t_media_ms": media_at(clocks, tid, t_lyrics) if t_lyrics else None}
    else:
        row["lyrics"] = {"status": None}
    syncs = []
    for (w, n, p) in evs:
        if n == "sync.auto" and p and p["track_id"] == tid:
            syncs.append(dict({k: v for k, v in p.items() if k != "track_id"}, wall=round(w),
                              media_ms=media_at(clocks, tid, w), conf=p.get("confidence")))
    row["sync"] = syncs
    locked = [s for s in syncs if s["state"] == "locked"]
    row["auto_final"] = syncs[-1] if syncs else None
    row["first_lock_media_ms"] = locked[0]["media_ms"] if locked else None
    row["snaps"] = sum(1 for c in clocks if c.get("kind") == "snap")
    try:
        a = svc._autosync
        row["autosync_runs"] = list(getattr(a, "runs", []))[-30:]
        row["autosync_coarse"] = list(getattr(a, "coarse", []))
        al = getattr(a, "_align", None)
        row["align_mode"] = getattr(al, "mode", None) if al is not None else "absent"
    except Exception:
        pass
    # ---- features: computed by the capture process (separate GIL) after playback
    res = cap.finish(case, tid, t_title, t_stop, clocks)
    row["capture_gaps"] = res.get("gaps")
    row["capture_segments"] = res.get("segments")
    row["capture"] = {"seconds": res.get("seconds"), "sr": res.get("sr"), "t0_media_ms": res.get("t0_media_ms")}
    # sidecar for independent verification of the feature timeline (numbers only, no audio)
    FEAT_DIR.mkdir(parents=True, exist_ok=True)
    side = {"case": case, "track_id": tid, "sr": res.get("sr"),
            "slice_first_sample_wall_ms": res.get("slice_first_sample_wall_ms"),
            "t_title_wall_ms": t_title, "t_stop_wall_ms": t_stop, "segments": res.get("segments"),
            "callbacks": res.get("callbacks"),
            "clock_events": [dict(p, recv_wall_ms=round(w, 1)) for (w, n, p) in evs if n == "clock.sync" and p],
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
    return row


class CaptureClient:
    """Drives tools.eval.capture_proc (loopback capture + features in its own process)."""

    def __init__(self):
        self.p = None

    def start(self):
        self.p = subprocess.Popen([sys.executable, "-m", "tools.eval.capture_proc"], cwd=ROOT,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        r = self._read()
        if not r.get("ready"):
            raise OSError(f"capture process failed: {r}")

    def _read(self) -> dict:
        while True:
            line = self.p.stdout.readline()
            if not line:
                return {"ok": False, "error": "capture process exited"}
            line = line.strip()
            if line.startswith("{"):
                return json.loads(line)

    def _send(self, obj) -> dict:
        try:
            self.p.stdin.write(json.dumps(obj) + "\n")
            self.p.stdin.flush()
        except OSError as e:
            return {"ok": False, "error": f"pipe: {e}"}
        return self._read()

    def rms_since(self, wall_ms: float) -> float:
        return float(self._send({"cmd": "rms", "since": wall_ms}).get("rms", 0.0))

    def finish(self, case, tid, w0, w1, clocks) -> dict:
        r = self._send({"cmd": "finish", "case": case, "track_id": tid, "w0": w0, "w1": w1, "clocks": clocks})
        try:
            self.p.wait(timeout=120)
        except Exception:
            self.p.kill()
        return r

    def abort(self):
        if self.p and self.p.poll() is None:
            try:
                self._send({"cmd": "abort"})
                self.p.wait(timeout=10)
            except Exception:
                self.p.kill()


def append_row(row: dict) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    with open(LIVE_JSONL, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=True) + "\n")


def done_cases() -> set[str]:
    if not LIVE_JSONL.exists():
        return set()
    out = set()
    for line in LIVE_JSONL.read_text(encoding="utf-8").splitlines():
        try:
            out.add(json.loads(line)["case"])
        except Exception:
            pass
    return out


def run_case_subprocess(spec: dict) -> dict:
    try:
        r = subprocess.run([sys.executable, "-m", "tools.eval.live", "case", "--spec", json.dumps(spec)],
                           cwd=ROOT, capture_output=True, text=True, timeout=CASE_TIMEOUT_S,
                           encoding="utf-8", errors="replace")
        lines = [l for l in r.stdout.splitlines() if l.startswith("{")]
        if lines:
            return json.loads(lines[-1])
        row = {"case": spec["case"], "kind": spec["kind"], "song": spec["song"], "video": spec["video"],
               "status": "crash", "stderr_tail": r.stderr[-600:]}
    except subprocess.TimeoutExpired:
        row = {"case": spec["case"], "kind": spec["kind"], "song": spec["song"], "video": spec["video"],
               "status": "timeout"}
    close_our_edge()
    return row


# ====================================================================== video choice

def _clean(s):
    from backend.normalize import norm
    return norm(s)


def pick_videos(song: dict, lrc_durations: list[float]) -> tuple[dict | None, dict | None]:
    """(audio upload ≈ album timing, official music video). Audio: Topic channel / '(Official Audio)' /
    lyric video whose length is within 3 s of an LRCLIB duration. MV: 'official (music) video' upload."""
    from backend.matcher import text_sim
    art, tit = song["artist"], song["title"]

    def relevant(v):
        t = _clean(v["title"])
        return _clean(tit) in t or text_sim(tit, v["title"]) > 0.6

    bad = re.compile(r"(?i)\b(live|remix|cover|karaoke|instrumental|sped|slowed|reverb|8d|nightcore|"
                     r"reaction|tutorial|piano|acoustic|extended|hour|loop|1 hour)\b")
    audio = mv = None
    res_a = yt_search(f"{art} {tit} official audio")
    for v in res_a:
        if bad.search(v["title"]) or not relevant(v):
            continue
        is_audio = (v["channel"].endswith(" - Topic") or re.search(r"(?i)official audio|\baudio\)|lyric", v["title"]))
        if is_audio and any(abs(v["length_s"] - d) <= 3 for d in lrc_durations):
            audio = v
            break
    res_m = yt_search(f"{art} {tit} official music video")
    for v in res_m:
        if bad.search(v["title"]) or not relevant(v):
            continue
        if re.search(r"(?i)official (music )?video|\(video\)|official mv", v["title"]) and (
                text_sim(art, v["channel"].replace("VEVO", "")) > 0.6 or "vevo" in v["channel"].lower()
                or _clean(art) in _clean(v["title"])):
            if audio is None or v["id"] != audio["id"]:
                mv = v
                break
    return audio, mv


def lrc_durations(song: dict) -> list[float]:
    from tools.eval.b1 import same_song_cands, song_rows
    rows = song_rows(CachedClient(), song)
    return sorted({c.duration_s for c in same_song_cands(rows, song) if c.duration_s and
                   (c.synced_lyrics or c.lyricsfile)})


# ====================================================================== drivers

CASE_TAG = ""  # appended to every case id (recapture passes, e.g. "__p1")


def case_id(song: dict, kind: str, vid: str, rep: int = 0) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", f"{song['artist']}_{song['title']}".lower()).strip("_")[:50]
    return f"{base}__{kind}__{vid}" + (f"__r{rep}" if rep else "") + CASE_TAG


def run_pair(song: dict, capture_s: float, repeat_audio: bool = False) -> list[dict]:
    if case_id(song, "skip", "none") in done_cases():
        return []
    durs = lrc_durations(song)
    if not durs:
        row = {"case": case_id(song, "skip", "none"), "song": song, "status": "no_lrc_candidates"}
        append_row(row)
        return [row]
    audio, mv = pick_videos(song, durs)
    if audio is None or mv is None:
        row = {"case": case_id(song, "skip", "none"), "song": song, "status": "no_video_pair",
               "have_audio": audio is not None, "have_mv": mv is not None}
        append_row(row)
        print(f"  skip {song['artist']} - {song['title']}: no video pair (audio={audio is not None}, mv={mv is not None})", flush=True)
        return [row]
    rows = []
    plan = [("audio", audio, 0), ("mv", mv, 0)] + ([("audio", audio, 1)] if repeat_audio else [])
    for kind, v, rep in plan:
        if STOP_FLAG.exists():
            break
        spec = {"case": case_id(song, kind, v["id"], rep), "song": song, "kind": kind, "video": v,
                "capture_s": capture_s, "lrc_durations": durs}
        if spec["case"] in done_cases():
            continue
        row = run_case_subprocess(spec)
        row["lrc_durations"] = durs
        append_row(row)
        rows.append(row)
        print(f"  {spec['case']}: {row.get('status')} lyrics={(row.get('lyrics') or {}).get('status')} "
              f"auto={(row.get('auto_final') or {}).get('offset_ms')} {(row.get('auto_final') or {}).get('state')}",
              flush=True)
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("case")
    c.add_argument("--spec", required=True)
    s = sub.add_parser("smoke")
    s.add_argument("--songs", default="")
    s.add_argument("--capture-s", type=float, default=CAPTURE_S)
    r = sub.add_parser("run")
    r.add_argument("--until", default="14:00")
    r.add_argument("--max-pairs", type=int, default=1000)
    r.add_argument("--capture-s", type=float, default=CAPTURE_S)
    r.add_argument("--song-list", default=str(EVAL_DIR / "results" / "b3_songs.json"))
    r.add_argument("--tag", default="")
    a = ap.parse_args(argv)
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if a.cmd == "case":
        spec = json.loads(a.spec)
        try:
            row = run_case(spec)
        except Exception as e:
            import traceback
            row = {"case": spec["case"], "kind": spec["kind"], "song": spec["song"], "video": spec["video"],
                   "status": "exception", "error": f"{type(e).__name__}: {e}"[:300],
                   "tb": traceback.format_exc()[-800:]}
            close_our_edge()
        print(json.dumps(row, ensure_ascii=True))
        return
    keep_awake(True)
    if a.cmd == "smoke":
        songs = json.loads(a.songs) if a.songs else [
            {"artist": "The Weeknd", "title": "Blinding Lights"},
            {"artist": "Dua Lipa", "title": "Levitating"},
            {"artist": "Coldplay", "title": "Yellow"}]
        for i, song in enumerate(songs):
            run_pair(song, a.capture_s, repeat_audio=(i == 0))
        return
    # run
    global CASE_TAG
    CASE_TAG = getattr(a, "tag", "") or ""
    hh, mm = (int(x) for x in a.until.split(":"))
    stop_at = dt.datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0)
    songs = json.loads(Path(a.song_list).read_text(encoding="utf-8"))
    pairs = 0
    for song in songs:
        if dt.datetime.now() >= stop_at or pairs >= a.max_pairs or STOP_FLAG.exists():
            break
        rows = run_pair(song, a.capture_s, repeat_audio=(pairs < 4))
        if sum(1 for r in rows if r.get("status") == "ok") >= 2:
            pairs += 1
        try:
            from tools.eval import b3_score
            b3_score.main([])
        except Exception as e:
            print(f"summary failed: {type(e).__name__}: {e}", flush=True)
    print(f"stopped: pairs this run {pairs}")


if __name__ == "__main__":
    main()
