"""Shared test helpers (no network, no WinRT)."""

from __future__ import annotations

import json
from pathlib import Path

from backend.lrclib import parse_record
from backend.models import Candidate

FIXTURES = Path(__file__).parent / "fixtures"

WORD_YAML = """\
version: '1.0'
metadata:
  title: Test Song
lines:
- text: Hello world again
  start_ms: 1000
  end_ms: 3000
  words:
  - text: 'Hello '
    start_ms: 1000
  - text: 'world '
    start_ms: 1500
  - text: again
    start_ms: 2200
- text: ''
  start_ms: 3000
  end_ms: 6000
- text: Second line
  start_ms: 6000
  end_ms: 8000
  words:
  - text: 'Second '
    start_ms: 6000
  - text: line
    start_ms: 7000
"""

LINE_YAML = """\
lines:
- text: First
  start_ms: 1000
  end_ms: 2500
- text: ''
  start_ms: 2500
  end_ms: 4000
- text: Second
  start_ms: 4000
  end_ms: 5000
"""

LRC = "[ar:Test]\n[00:01.00] First line\n[00:03.50]\n[00:05.250] Second line\n[00:07.00] Third\n"


def cand(id=1, track="Starboy", artist="The Weeknd", duration=230.0, *, word=False, synced=True,
         plain=True, instrumental=False, lyricsfile=None) -> Candidate:
    lf = lyricsfile if lyricsfile is not None else (WORD_YAML if word else None)
    return Candidate(
        id=id, track_name=track, artist_name=artist, album_name="Album", duration_s=duration,
        instrumental=instrumental, plain_lyrics="Line one\nLine two" if plain else None,
        synced_lyrics=LRC if synced else None, lyricsfile=lf, has_word_sync=bool(word and lf),
    )


def load_fixture_records(name: str) -> list[Candidate]:
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = [data]
    return [c for c in (parse_record(r) for r in data) if c is not None]
