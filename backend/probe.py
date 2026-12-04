"""Debug probe: `python -m backend.probe` (current GSMTC session) or
`python -m backend.probe --artist A --title T [--duration SECONDS] [--source APP]`.

Prints the selected session, the cleaned query plan, every LRCLIB request, candidate scores and the
final status. Uses the network (<= 4 LRCLIB requests). Never prints lyrics text.
"""

from __future__ import annotations

import argparse
import json
import asyncio
import sys
import time
from pathlib import Path

from .gsmtc import GsmtcMedia
from .lookup import lookup
from .lrclib import LrclibClient


def _reconfigure_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


async def _read_session():
    media = GsmtcMedia()
    await media.init()
    sessions = list(media._mgr.get_sessions() or [])
    print(f"sessions: {len(sessions)}")
    for s in sessions:
        try:
            p = await s.try_get_media_properties_async()
            print(f"  - {s.source_app_user_model_id!s:<28} status={int(s.get_playback_info().playback_status)} "
                  f"artist={p.artist!r} title={p.title!r}")
        except OSError as e:
            print(f"  - <unreadable session: {e}>")
    snap = await media.poll(int(time.time() * 1000))
    art = None
    if snap is not None and snap.thumbnail_ref is not None:
        try:
            from .gsmtc import artwork_data_uri
            data = await media.read_thumbnail(snap.thumbnail_ref)
            uri = artwork_data_uri(data)
            art = f"{uri[:30]}... ({len(data)} bytes)" if uri else f"rejected ({len(data or b'')} bytes)"
        except Exception as e:
            art = f"error {type(e).__name__}"
    return snap, art


class _RecordingClient(LrclibClient):
    """Saves every decoded JSON response as <dir>/resp_<n>.json (for offline fixtures)."""

    def __init__(self, directory: str):
        super().__init__()
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._n = 0

    def _request(self, path, params, *, allow_404=False):
        data = super()._request(path, params, allow_404=allow_404)
        self._n += 1
        out = self._dir / f"resp_{self._n}.json"
        out.write_text(json.dumps({"path": path, "params": params, "data": data}, ensure_ascii=False), encoding="utf-8")
        return data


def main(argv=None) -> int:
    _reconfigure_stdout()
    ap = argparse.ArgumentParser(prog="python -m backend.probe")
    ap.add_argument("--artist")
    ap.add_argument("--title")
    ap.add_argument("--duration", type=float, help="seconds")
    ap.add_argument("--source", default="Spotify.exe")
    ap.add_argument("--save", help="directory to save raw LRCLIB JSON responses (test fixtures)")
    args = ap.parse_args(argv)

    if args.title:
        artist, title, source = args.artist or "", args.title, args.source
        duration_ms = int(args.duration * 1000) if args.duration else None
        print(f"manual: source={source!r} artist={artist!r} title={title!r} duration_ms={duration_ms}")
    else:
        snap, art = asyncio.run(_read_session())
        if snap is None:
            print("selected: none (no playing/paused session)")
            return 0
        print(f"selected: {snap.session_key} status={snap.status} rate={snap.rate}")
        print(f"  artist={snap.artist!r} title={snap.title!r} album={snap.album!r}")
        print(f"  duration_ms={snap.duration_ms} position_ms={snap.position_ms} updated_unix_ms={snap.updated_unix_ms}"
              f" (age {(int(time.time()*1000) - snap.updated_unix_ms) / 1000 if snap.updated_unix_ms else '?'} s)")
        print(f"  controls play_pause={snap.can_play_pause} next={snap.can_next} prev={snap.can_previous}"
              f" seek={snap.can_seek}  artwork={art}")
        artist, title, source, duration_ms = snap.artist, snap.title, snap.source_app, snap.duration_ms

    client = _RecordingClient(args.save) if args.save else LrclibClient()
    t0 = time.monotonic()
    out = lookup(artist, title, duration_ms, source, client, verbose=True)
    for line in out.debug:
        print(line)
    print(f"status: {out.status}  match={out.match}  lines={len(out.lines)} "
          f"words={sum(len(l['words']) for l in out.lines)}  requests={out.requests_made} "
          f"({time.monotonic() - t0:.2f} s)")
    client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
