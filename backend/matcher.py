"""Candidate scoring and accept/reject (DESIGN_NOTES "Track matching" steps 4-8).

S = 0.40*T + 0.30*A + 0.20*D + 0.10*F   (duration unknown -> weights renormalised without D)

Strict path (all sources): hard rejects, accept S >= 0.90 with margin >= 0.08 over the best *different*
song. Timing from the accepted record is used (word/line sync).

Relaxed "video" path (YouTube-style sessions only, when the strict path found nothing): browser/music-video
durations include intros/outros, so duration is dropped from the score, but title and artist must be
near-exact (T >= 0.92, A >= 0.85), S >= 0.90, margin >= 0.08, and the duration gap bounded. Because the
recording's timing cannot be trusted against the video timeline, a relaxed match is emitted as `unsynced`
(text only, no highlight) -- identity is confident, timing is not, so no timing is shown.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher

from .models import Candidate, Query, QueryPlan
import re

from .normalize import (
    DASH_SPLIT_RE, base_title, channel_artist, clean_artist, clean_title, norm, similar_names, split_artists, version_tokens,
)

_CHANNELISH_RE = re.compile(r"vevo\s*$|-\s*topic\s*$", re.IGNORECASE)

ACCEPT_S = 0.90
MARGIN = 0.08
PREFER_WINDOW = 0.03
MIN_TITLE = 0.70
MIN_ARTIST = 0.60
RELAXED_MIN_TITLE = 0.92
RELAXED_MIN_ARTIST = 0.85
SAME_SONG_TITLE = 0.90
SAME_SONG_ARTIST = 0.85


def ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def token_sort_ratio(a: str, b: str) -> float:
    return ratio(" ".join(sorted(a.split())), " ".join(sorted(b.split())))


def text_sim(a: str, b: str) -> float:
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    s = max(ratio(na, nb), token_sort_ratio(na, nb), ratio(na.replace(" ", ""), nb.replace(" ", "")))
    return s


VERSION_SAME_DURATION_S = 2.0


def title_sim(query_title: str, cand_title: str) -> float:
    """Similarity of the *base* titles; version markers are judged separately (version_conflict)."""
    return text_sim(base_title(query_title), base_title(cand_title))


def version_conflict(query_title: str, c: Candidate, cand_title: str, duration_ms: int | None,
                     q_feats=()) -> bool:
    """Hard rule 0: "Song (Remix)" must not match the original (or vice versa). Markers may come from the
    record's title or album. A record without the marker is acceptable only when its duration agrees within
    2 s (same recording, e.g. a re-labelled upload); otherwise it is a different version."""
    qv = version_tokens(query_title) - GENERIC_VERSION
    cv = (version_tokens(cand_title) - GENERIC_VERSION) | record_versions(c)
    if qv == cv:
        return False
    if cv - qv:  # the record is a remix/live/... the user is not playing
        return True
    # the user plays a version the record does not name: same recording only if the duration agrees AND the
    # record credits every featured artist of the query (a remix "ft. Ariana Grande" is not the solo original)
    if q_feats:
        _, _, cf = candidate_parts(c)
        if feature_score(q_feats, cf) < 1.0:
            return True
    return not (duration_ms and c.duration_s and abs(duration_ms / 1000 - c.duration_s) <= VERSION_SAME_DURATION_S)


def artist_sim(query_artist: str, cand_artist: str) -> float:
    """Best similarity between the query artist and the candidate credit; matching only a
    secondary credited artist (not the primary) is slightly discounted."""
    if not norm(query_artist) or not norm(cand_artist):
        return 0.0
    q_parts = [query_artist] + split_artists(query_artist)
    c_parts = split_artists(cand_artist)
    best = text_sim(query_artist, cand_artist)
    for i, cp in enumerate(c_parts):
        for qp in q_parts:
            s = text_sim(qp, cp)
            if i > 0:
                s *= 0.9
            best = max(best, s)
    return best


def duration_score(query_ms: int | None, cand_s: float | None) -> float | None:
    if not query_ms or cand_s is None or cand_s <= 0:
        return None
    ds = query_ms / 1000.0
    return max(0.0, 1.0 - abs(ds - cand_s) / max(5.0, 0.03 * ds))


def duration_hard_reject(query_ms: int | None, cand_s: float | None) -> bool:
    if not query_ms or cand_s is None or cand_s <= 0:
        return False
    ds = query_ms / 1000.0
    return abs(ds - cand_s) > max(15.0, 0.08 * ds)


def relaxed_duration_ok(query_ms: int | None, cand_s: float | None) -> bool:
    """Video vs recording: allow intros/outros up to max(120 s, 60 %) of the recording."""
    if not query_ms or cand_s is None or cand_s <= 0:
        return True
    ds = query_ms / 1000.0
    return abs(ds - cand_s) <= max(120.0, 0.6 * cand_s)


def _feat_set(names) -> set[str]:
    return {norm(n) for n in names if norm(n)}


def feature_score(query_feats, cand_feats) -> float:
    q, c = _feat_set(query_feats), _feat_set(cand_feats)
    if not q and not c:
        return 1.0
    if not q or not c:
        return 0.5
    hits = sum(1 for x in q if any(ratio(x, y) >= 0.85 for y in c))
    union = len(q) + len(c) - hits
    return hits / union if union else 1.0


def candidate_parts(c: Candidate) -> tuple[str, str, list[str]]:
    """(clean title, artist credit, featured artists) for an LRCLIB record.

    User-submitted records often carry YouTube metadata ("Dua Lipa - Levitating (Official Lyrics Video)"
    by "Dua Lipa - Topic"), so channel suffixes are stripped and an "Artist - Title" prefix that repeats
    the credited artist is removed."""
    artist = c.artist_name
    if _CHANNELISH_RE.search(artist):
        artist = channel_artist(artist) or artist
    t, tfeats, _ = clean_title(c.track_name)
    parts = DASH_SPLIT_RE.split(t, maxsplit=1)
    left_primary, left_feats = clean_artist(parts[0]) if len(parts) == 2 else ("", [])
    if len(parts) == 2 and parts[1].strip() and (similar_names(parts[0], artist) or similar_names(left_primary, artist)):
        t2, f2, _ = clean_title(parts[1])
        if t2:  # "The Weeknd, Ariana Grande - Die For You (Remix)" by "The Weeknd"
            t, tfeats = t2, tfeats + f2 + left_feats
    _, afeats = clean_artist(artist)
    extra = [p for p in split_artists(artist)[1:]]
    feats = list(dict.fromkeys(tfeats + afeats + extra))
    return t or c.track_name, artist, feats


@dataclass
class Scored:
    cand: Candidate
    query: Query
    T: float
    A: float
    D: float | None
    F: float
    S: float
    S_nodur: float
    reject: str | None = None  # hard-reject reason (strict path)

    def row(self) -> str:
        d = "  -  " if self.D is None else f"{self.D:.2f}"
        dur = "?" if self.cand.duration_s is None else f"{self.cand.duration_s:.0f}s"
        flags = ("W" if self.cand.has_word_sync else "-") + ("S" if self.cand.synced_lyrics else "-") + (
            "P" if self.cand.plain_lyrics else "-") + ("I" if self.cand.instrumental else "-")
        return (f"#{self.cand.id:<9} S={self.S:.3f} S0={self.S_nodur:.3f} T={self.T:.2f} A={self.A:.2f} "
                f"D={d} F={self.F:.2f} {dur:>5} {flags} {self.reject or 'ok':<18} "
                f"{self.cand.artist_name[:28]!s} | {self.cand.track_name[:40]!s} [{self.query.origin}]")


def score_one(c: Candidate, q: Query, duration_ms: int | None) -> Scored:
    ct, ca, cf = candidate_parts(c)
    T = title_sim(q.title, ct)
    A = artist_sim(q.artist, ca)
    # featured artist credited as the query's artist (e.g. query artist is the feature)
    if A < MIN_ARTIST and any(text_sim(q.artist, f) >= 0.9 for f in cf):
        A = 0.85
    D = duration_score(duration_ms, c.duration_s)
    F = feature_score(q.feats, cf)
    base = 0.40 * T + 0.30 * A + 0.10 * F
    S_nodur = base / 0.80
    S = base + 0.20 * D if D is not None else S_nodur
    reject = None
    if version_conflict(q.title, c, ct, duration_ms, q.feats):
        reject = "version"
    elif T < MIN_TITLE:
        reject = "title"
    elif A < MIN_ARTIST:
        reject = "artist"
    elif duration_hard_reject(duration_ms, c.duration_s):
        reject = "duration"
    return Scored(c, q, T, A, D, F, S, S_nodur, reject)


def score_candidate(c: Candidate, plan: QueryPlan, duration_ms: int | None) -> Scored:
    """Best interpretation for this candidate (non-rejected first, then highest S)."""
    scored = [score_one(c, q, duration_ms) for q in plan.queries]
    scored.sort(key=lambda s: (s.reject is None, s.S), reverse=True)
    return scored[0]


def same_song(a: Candidate, b: Candidate) -> bool:
    at, aa, _ = candidate_parts(a)
    bt, ba, _ = candidate_parts(b)
    if record_versions(a) != record_versions(b):
        return False
    return (text_sim(base_title(at), base_title(bt)) >= SAME_SONG_TITLE
            and artist_sim(aa, ba) >= SAME_SONG_ARTIST)


GENERIC_VERSION = frozenset({"version", "edit"})  # "(Explicit Version)", "Radio Edit" do not name a version


def record_versions(c: Candidate) -> frozenset[str]:
    """Version markers named by an LRCLIB record's title or album (remix, live, acoustic ...)."""
    return (version_tokens(c.track_name) | version_tokens(c.album_name or "")) - GENERIC_VERSION


@dataclass
class Decision:
    accepted: Candidate | None
    score: float
    timed: bool  # True: strict match, timing usable. False: relaxed (video) match -> unsynced only
    path: str  # strict | relaxed | none
    reason: str
    scored: list[Scored] = field(default_factory=list)
    # same-song records in preference order (accepted first); used when the preferred record turns out
    # to be unusable, e.g. a poisoned word-sync duplicate (SEC-02)
    alternatives: list[Candidate] = field(default_factory=list)


def _sync_rank(c: Candidate) -> int:
    if c.instrumental:
        return 0
    if c.has_word_sync and c.lyricsfile:
        return 3
    if c.synced_lyrics or c.lyricsfile:
        return 2
    if c.plain_lyrics:
        return 1
    return 0


def _margin(best: Scored, all_scored: list[Scored], key) -> float:
    # a record of another *version* (remix, karaoke, live ...) is already rejected; it is not an identity rival
    competitors = [key(s) for s in all_scored if s.reject != "version" and not same_song(s.cand, best.cand)]
    return key(best) - max(competitors) if competitors else 1.0


def decide(cands: list[Candidate], plan: QueryPlan, duration_ms: int | None) -> Decision:
    uniq: dict[int, Candidate] = {}
    for c in cands:
        uniq.setdefault(c.id, c)
    scored = [score_candidate(c, plan, duration_ms) for c in uniq.values()]
    scored.sort(key=lambda s: s.S, reverse=True)
    if not scored:
        return Decision(None, 0.0, False, "none", "no candidates", scored)

    # ---- strict path
    ok = [s for s in scored if s.reject is None]
    if ok:
        best = ok[0]
        m = _margin(best, scored, lambda s: s.S)
        if best.S >= ACCEPT_S and m >= MARGIN:
            pool = [s for s in ok if s.S >= ACCEPT_S and best.S - s.S <= PREFER_WINDOW
                    and same_song(s.cand, best.cand)]
            pool.sort(key=lambda s: (_sync_rank(s.cand), s.S), reverse=True)
            pick = pool[0] if pool else best
            return Decision(pick.cand, pick.S, True, "strict", f"S={best.S:.3f} margin={m:.3f}", scored,
                            [s.cand for s in pool] or [pick.cand])
        strict_reason = f"best S={best.S:.3f} margin={m:.3f} below threshold"
    else:
        strict_reason = "all candidates hard-rejected"

    # ---- relaxed (video) path: identity from title+artist, no timing
    if plan.video_like and duration_ms:
        rel = [s for s in scored
               if s.reject != "version" and s.T >= RELAXED_MIN_TITLE and s.A >= RELAXED_MIN_ARTIST
               and relaxed_duration_ok(duration_ms, s.cand.duration_s)]
        rel.sort(key=lambda s: s.S_nodur, reverse=True)
        if rel:
            best = rel[0]
            m = _margin(best, scored, lambda s: s.S_nodur)
            if best.S_nodur >= ACCEPT_S and m >= MARGIN:
                pool = [s for s in rel if same_song(s.cand, best.cand)
                        and (s.cand.plain_lyrics or s.cand.synced_lyrics or s.cand.instrumental)]
                pool.sort(key=lambda s: (s.S_nodur, bool(s.cand.plain_lyrics)), reverse=True)
                pick = pool[0] if pool else best
                return Decision(pick.cand, pick.S_nodur, False, "relaxed",
                                f"{strict_reason}; relaxed S0={best.S_nodur:.3f} margin={m:.3f}", scored,
                                [s.cand for s in pool] or [pick.cand])
    return Decision(None, scored[0].S, False, "none", strict_reason, scored)
