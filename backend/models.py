"""Plain data types shared by backend modules (no I/O here)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# lyrics.loaded statuses (PROTOCOL)
LOADING = "loading"
WORD_SYNCED = "word_synced"
LINE_SYNCED = "line_synced"
UNSYNCED = "unsynced"
INSTRUMENTAL = "instrumental"
NOT_FOUND = "not_found"
ERROR = "error"
LYRICS_STATUSES = frozenset(
    {LOADING, WORD_SYNCED, LINE_SYNCED, UNSYNCED, INSTRUMENTAL, NOT_FOUND, ERROR}
)
FOUND_STATUSES = frozenset({WORD_SYNCED, LINE_SYNCED, UNSYNCED, INSTRUMENTAL})

# playback statuses (PROTOCOL playback.state / clock.sync)
PLAYING = "playing"
PAUSED = "paused"
STOPPED = "stopped"
CHANGING = "changing"
UNKNOWN = "unknown"
PLAYBACK_STATUSES = frozenset({PLAYING, PAUSED, STOPPED, CHANGING, UNKNOWN})

SOURCE = "lrclib"


@dataclass
class SessionSnapshot:
    """One poll of the selected GSMTC session, already converted to plain values."""

    session_key: str
    source_app: str
    title: str
    artist: str
    album: str
    duration_ms: int | None
    position_ms: int
    updated_unix_ms: int | None  # GSMTC last_updated_time as Unix ms (None if unknown)
    status: str
    rate: float | None
    can_play_pause: bool = False
    can_next: bool = False
    can_previous: bool = False
    can_seek: bool = False
    thumbnail_ref: Any = field(default=None, repr=False, compare=False)


@dataclass
class Candidate:
    """One validated LRCLIB record."""

    id: int
    track_name: str
    artist_name: str
    album_name: str | None
    duration_s: float | None
    instrumental: bool
    plain_lyrics: str | None
    synced_lyrics: str | None
    lyricsfile: str | None
    has_word_sync: bool


@dataclass(frozen=True)
class Query:
    """One interpretation of the session metadata (artist, title, featured artists)."""

    artist: str
    title: str
    feats: tuple[str, ...] = ()
    origin: str = "meta"  # meta | split | channel


@dataclass
class QueryPlan:
    queries: list[Query]
    primary: Query
    video_like: bool


@dataclass
class LookupOutcome:
    status: str
    lines: list[dict]
    match: dict | None
    network_error: bool = False
    requests_made: int = 0
    degraded: bool = False  # some response was unusable: a not_found must not be cached
    hints: dict = field(default_factory=dict)  # A6 timing hints for AutoSync (not part of the payload)
    debug: list[str] = field(default_factory=list)

    def payload(self, track_id: str) -> dict:
        return lyrics_payload(track_id, self.status, self.lines, self.match)


def lyrics_payload(track_id: str, status: str, lines: list | None = None, match: dict | None = None) -> dict:
    if status not in (WORD_SYNCED, LINE_SYNCED, UNSYNCED):
        lines, match = [], None
    return {
        "track_id": track_id,
        "status": status,
        "source": SOURCE,
        "match": match,
        "lines": lines or [],
    }
