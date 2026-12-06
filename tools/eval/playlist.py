"""Recapture in ONE tab of the user's existing Edge window (lead-approved, 2026-12-06): a YouTube
watch_videos playlist opened once with plain `msedge.exe "<url>"` (no profile / new-window flags), then
media controls only (GSMTC play / skip-next / pause on the session showing our titles). Captures and the
real pipeline are recorded by the passive harness (tools.eval.passive), which must be running.

  python -m tools.eval.playlist plan       # resolve video IDs, print the order (no browser)
  python -m tools.eval.playlist run [--per-video-s 105] [--until 08:00]

Never sends keystrokes, never closes or touches other tabs/windows. Pauses another session only if it is
actively playing at start (once). Ads appear in GSMTC under their own titles and are waited out.
At the end (or --until) the playlist session is paused and the tab left open.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import subprocess
import sys
import time
from difflib import SequenceMatcher

from tools.eval.live import EDGE, EVAL_DIR, keep_awake, lrc_durations, pick_videos, yt_search

PLAN = EVAL_DIR / "results" / "playlist_plan.json"
LOG = EVAL_DIR / "results" / "playlist.jsonl"
SONGS = [("Pitbull", "International Love"), ("Kesha", "Only Love Can Save Us Now"), ("Vance Joy", "I'm with You"),
         ("Dua Lipa", "Levitating"), ("Ravyn Lenae", "Love Me Not"), ("Selena Gomez", "Lose You To Love Me"),
         ("Tom Odell", "Another Love"), ("Dua Lipa", "Love Again"), ("Kelly Clarkson", "The Trouble With Love Is"),
         ("Lady Gaga", "Bad Romance"), ("Katy Perry", "Last Friday Night (T.G.I.F.)")]


def tsim(a, b):
    a, b = (a or "").casefold().strip(), (b or "").casefold().strip()
    return 1.0 if a == b else SequenceMatcher(None, a, b).ratio()


def log(**kw):
    kw["t"] = dt.datetime.now().isoformat(timespec="seconds")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(kw, ensure_ascii=True) + "\n")
    print(json.dumps(kw, ensure_ascii=True), flush=True)


def cmd_plan():
    items = []
    for artist, title in SONGS:
        song = {"artist": artist, "title": title}
        durs = lrc_durations(song)
        audio, mv = pick_videos(song, durs) if durs else (None, None)
        if mv is None:  # official MV search only (e.g. new songs not in the cached pair set)
            for v in yt_search(f"{artist} {title} official music video"):
                if "official" in v["title"].lower() and "video" in v["title"].lower() and title.lower()[:8] in v["title"].lower():
                    mv = v
                    break
        for kind, v in (("mv", mv), ("audio", audio)):
            if v:
                items.append({"song": song, "kind": kind, **v})
        print(f"{artist} - {title}: mv={'yes' if mv else 'no'} audio={'yes' if audio else 'no'}")
    items = items[:50]
    PLAN.write_text(json.dumps(items, indent=1), encoding="utf-8")
    print(f"{len(items)} videos -> {PLAN}")


async def sessions():
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
    mgr = await M.request_async()
    out = []
    for s in list(mgr.get_sessions() or []):
        try:
            p = await s.try_get_media_properties_async()
            out.append((s, int(s.get_playback_info().playback_status), p.title if p else ""))
        except OSError:
            continue
    return out


async def find(title_pred):
    for s, st, t in await sessions():
        if title_pred(t):
            return s, st, t
    return None


def cmd_run(per_video_s: float, until: str):
    items = json.loads(PLAN.read_text(encoding="utf-8"))
    ids = [it["id"] for it in items]
    titles = {it["title"] for it in items}
    ours = lambda t: any(tsim(t, x) >= 0.85 for x in titles)
    hh, mm = (int(x) for x in until.split(":"))
    stop_at = dt.datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0)
    if stop_at < dt.datetime.now():
        stop_at += dt.timedelta(days=1)
    keep_awake(True)
    # pause other media only if actively playing now (once)
    for s, st, t in asyncio.run(sessions()):
        if st == 4 and not ours(t):
            asyncio.run(_pause(s))
            log(event="paused_foreign_session_at_start", title=t[:60])
    url = "https://www.youtube.com/watch_videos?video_ids=" + ",".join(ids)
    subprocess.Popen([EDGE, url])  # one new tab in the existing window: no profile / window flags
    log(event="opened_playlist", n=len(ids))
    try:
        for k, it in enumerate(items):
            if dt.datetime.now() >= stop_at:
                log(event="until_reached")
                break
            want = lambda t, x=it["title"]: tsim(t, x) >= 0.85
            t0 = time.time()
            got = None
            while time.time() - t0 < 120:  # ads show under their own titles: wait them out
                got = asyncio.run(find(want))
                if got and got[1] == 4:
                    break
                if got and got[1] == 5 and time.time() - t0 > 8:  # our video loaded but paused (autoplay blocked)
                    asyncio.run(_play(got[0]))
                time.sleep(1.0)
            if not got or got[1] != 4:
                log(event="title_not_playing", k=k, expected=it["title"][:60])
                # advance anyway if the session currently shows another of our titles
                cur = asyncio.run(find(ours))
                if cur:
                    asyncio.run(_next(cur[0]))
                continue
            log(event="playing", k=k, kind=it["kind"], song=it["song"], video=it["id"], wait_s=round(time.time() - t0))
            t_play = time.time()
            while time.time() - t_play < per_video_s:
                cur = asyncio.run(find(want))
                if cur is None:  # mid-roll ad or the user changed something: stop waiting on this one
                    break
                time.sleep(2.0)
            if k + 1 < len(items):
                cur = asyncio.run(find(want))
                if cur:
                    asyncio.run(_next(cur[0]))
                    log(event="skip_next", k=k)
    finally:
        # a late-loading next video can start after the first pause: check a few times
        paused = 0
        for _ in range(6):
            cur = asyncio.run(find(ours))
            if cur and cur[1] == 4:
                asyncio.run(_pause(cur[0]))
                paused += 1
            time.sleep(5)
        log(event="done_paused", pauses=paused)


async def _pause(s):
    await s.try_pause_async()


async def _play(s):
    await s.try_play_async()


async def _next(s):
    await s.try_skip_next_async()


def main(argv=None):
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    r = sub.add_parser("run")
    r.add_argument("--per-video-s", type=float, default=105.0)
    r.add_argument("--until", default="08:30")
    a = ap.parse_args(argv)
    if a.cmd == "plan":
        cmd_plan()
    else:
        cmd_run(a.per_video_s, a.until)


if __name__ == "__main__":
    main()
