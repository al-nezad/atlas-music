"""Retrieval orchestration: at most 4 LRCLIB requests per track, stop as soon as a strict match exists.

Order (DESIGN_NOTES step 3):
  1. /api/get (clean artist, title, duration)  -- skipped for video-like sessions: their duration never
     matches an LRCLIB row exactly, so the request would be wasted.
  2. /api/search?track_name&artist_name
  3. /api/search?q=artist title
  4. /api/search?track_name=title  (title only)
For video-like sessions with an alternative interpretation (channel name as artist) that search replaces
step 3's duplicate. A strict /api/get hit without word sync spends one search looking for a word-synced
upload of the same song. Any network failure aborts with `error` unless a match was already accepted;
an unusable single response (oversize, malformed) is skipped and the next step runs.
"""

from __future__ import annotations

import logging
from typing import Callable

from .lrclib import LrclibClient, LrclibNetworkError, LrclibResponseError
from .matcher import decide
from .models import (
    ERROR, INSTRUMENTAL, LINE_SYNCED, NOT_FOUND, UNSYNCED, WORD_SYNCED, Candidate, LookupOutcome, QueryPlan,
)
from .normalize import base_title, build_plan, norm
from .parser import build_lyrics
from .matcher import same_song
from .timing import agrees, consistent, is_generated, retime_words, timing_agreement

log = logging.getLogger("atlasmusic.backend.lookup")

MAX_REQUESTS = 4


def _steps(plan: QueryPlan, duration_ms: int | None):
    p = plan.primary
    # search with the base title so LRCLIB returns every version; scoring then requires the right one
    p = type(p)(p.artist, base_title(p.title), p.feats, p.origin)
    steps = []
    if not plan.video_like and duration_ms:
        steps.append(("get", dict(artist=p.artist, title=p.title, duration_s=round(duration_ms / 1000))))
    steps.append(("search", dict(track_name=p.title, artist_name=p.artist)))
    full = plan.primary.title
    # the versioned title ("Die For You (Remix)") as free text finds records that name the version
    steps.append(("search", dict(q=f"{p.artist} {full if full != p.title else p.title}".strip())))
    alt = next((q for q in plan.queries[1:] if norm(q.artist) != norm(p.artist)), None)
    if alt is not None and alt.artist:
        steps.append(("search", dict(q=f"{alt.artist} {alt.title}".strip())))
    steps.append(("search", dict(track_name=p.title)))
    # drop duplicates, keep order, cap
    seen, out = set(), []
    for kind, kw in steps:
        k = (kind, tuple(sorted((a, norm(str(b))) for a, b in kw.items())))
        if k not in seen:
            seen.add(k)
            out.append((kind, kw))
    return out[:MAX_REQUESTS]


def lookup(
    artist: str,
    title: str,
    duration_ms: int | None,
    source_app: str,
    client: LrclibClient,
    *,
    cancelled: Callable[[], bool] = lambda: False,
    verbose: bool = False,
) -> LookupOutcome:
    plan = build_plan(artist, title, source_app)
    dbg: list[str] = []
    if verbose:
        dbg.append(f"plan video_like={plan.video_like} queries=" + "; ".join(
            f"[{q.origin}] {q.artist!r} / {q.title!r} feats={list(q.feats)}" for q in plan.queries))
    if not plan.primary.title:
        return LookupOutcome(NOT_FOUND, [], None, debug=dbg)

    cands: list[Candidate] = []
    made = 0
    decision = None
    get_hit_needs_upgrade = False
    degraded = False
    for kind, kw in _steps(plan, duration_ms):
        if cancelled():
            return LookupOutcome(NOT_FOUND, [], None, requests_made=made, debug=dbg + ["cancelled"])
        if decision is not None and decision.path == "strict" and not get_hit_needs_upgrade:
            break
        try:
            acquire = getattr(client, "acquire", None)  # global rate limit (SEC-05)
            if acquire is not None and not acquire(cancelled):
                return LookupOutcome(NOT_FOUND, [], None, requests_made=made, debug=dbg + ["cancelled"])
            made += 1
            got = client.get(**kw) if kind == "get" else client.search(**kw)
            if verbose:
                dbg.append(f"req {made}: {kind} {kw} -> {len(got)} rows")
        except LrclibNetworkError as e:
            log.info("lrclib network error on request %d: %s", made, e)
            dbg.append(f"req {made}: {kind} network error {e}")
            if decision is not None and decision.path == "strict":
                break  # keep what we have
            return LookupOutcome(ERROR, [], None, network_error=True, requests_made=made, debug=dbg)
        except LrclibResponseError as e:
            log.info("lrclib bad response on request %d: %s", made, e)
            dbg.append(f"req {made}: {kind} bad response {e}")
            degraded = True
            continue
        cands.extend(got)
        prev_strict = decision is not None and decision.path == "strict"
        decision = decide(cands, plan, duration_ms)
        if prev_strict:
            get_hit_needs_upgrade = False  # one upgrade search only
        elif decision.path == "strict":
            c = decision.accepted
            get_hit_needs_upgrade = kind == "get" and not (c.has_word_sync or c.instrumental)

    if decision is None:
        decision = decide(cands, plan, duration_ms)
    if verbose:
        for s in decision.scored[:15]:
            dbg.append("  " + s.row())
        dbg.append(f"decision: {decision.path} ({decision.reason})")
    if decision.accepted is None:
        return LookupOutcome(NOT_FOUND, [], None, requests_made=made, debug=dbg, degraded=degraded)
    if decision.timed:
        chosen = _choose_timed(decision, duration_ms, dbg if verbose else None)
        if chosen is not None:
            status, lines, c, hints = chosen
            match = {"lrclib_id": c.id, "artist": c.artist_name, "title": c.track_name,
                     "score": round(decision.score, 3)}
            return LookupOutcome(status, lines, match, requests_made=made, debug=dbg, hints=hints)
    # Build from the preferred record; if it under-delivers (e.g. its lyricsfile is malformed), try the
    # next same-song records and keep the richest usable result (at most MAX_ALTERNATIVES parses).
    best = None
    for c in (decision.alternatives or [decision.accepted])[:MAX_ALTERNATIVES]:
        status, lines = build_lyrics(c, duration_ms, decision.timed)
        rank = _RANK.get(status, 0)
        if best is None or rank > best[0]:
            best = (rank, status, lines, c)
        if rank >= _promised_rank(c, decision.timed):
            break
    _, status, lines, c = best
    match = {"lrclib_id": c.id, "artist": c.artist_name, "title": c.track_name, "score": round(decision.score, 3)}
    if status == NOT_FOUND:
        match, lines = None, []
    return LookupOutcome(status, lines, match, requests_made=made, debug=dbg)


MAX_ALTERNATIVES = 5
DISAGREE_MS = 1000
MAX_TIMED_PARSE = 12


MAX_TIMING_CLUSTERS = 4  # shown record's cluster included


def timing_alternatives(parsed: dict, shown_id, score: float) -> list[dict]:
    """Same-song records whose line timing does NOT agree with the shown record, one representative per
    timing cluster (records that agree with each other form one cluster), at most MAX_TIMING_CLUSTERS - 1.
    The global aligner (backend.align) scores them against the captured audio and may switch the shown
    version when one fits clearly better (Hard rule 0: the playing media decides). Each entry:
    {"lrclib_id", "status", "lines", "match", "lrc_duration_ms"}."""
    reps = [shown_id]
    out = []
    for cid, (c, st, ln) in parsed.items():
        if cid == shown_id or len(reps) >= MAX_TIMING_CLUSTERS:
            continue
        same = False
        for rid in reps:
            ag = timing_agreement(parsed[rid][2], ln)
            if ag is not None and abs(ag[1]) <= AGREE_CLUSTER_MS and ag[2] <= AGREE_CLUSTER_MS:
                same = True
                break
        if same:
            continue
        reps.append(cid)
        out.append({"lrclib_id": c.id, "status": st, "lines": ln,
                    "match": {"lrclib_id": c.id, "artist": c.artist_name, "title": c.track_name,
                              "score": round(score, 3)},
                    "lrc_duration_ms": int(c.duration_s * 1000) if c.duration_s else None})
    return out


AGREE_CLUSTER_MS = 300


def _dur_gap(c: Candidate, duration_ms: int | None) -> float:
    if not duration_ms or c.duration_s is None:
        return 0.0
    return abs(c.duration_s * 1000 - duration_ms)


def _choose_timed(decision, duration_ms, dbg):
    """Hard rule 0 / A6: timing correctness beats word-sync richness.

    1. Timing base = the synced same-song record whose duration is closest to the playing media.
    2. A word-synced record may replace it only if its line timing agrees (median |delta| <= 250 ms,
       MAD <= 150 ms); if its delta is consistent but larger, its words are re-timed onto the base lines.
    3. Otherwise the base stays (line_synced). Records that disagree by > 1 s are flagged for AutoSync's
       wide search. Returns (status, lines, record whose timing is shown, hints) or None."""
    pool, seen = [], set()
    # every accepted-identity record (any duration within tolerance), not only the +-0.03 score window:
    # a real-timed record must be able to replace a generated-timing one (Hard rule 0)
    same = [s.cand for s in decision.scored if s.reject is None and same_song(s.cand, decision.accepted)]
    for c in (decision.alternatives or []) + [decision.accepted] + same:
        if c.id not in seen:
            seen.add(c.id)
            pool.append(c)
    synced = [c for c in pool if not c.instrumental and (c.synced_lyrics or c.lyricsfile)]
    if not synced:
        return None
    parsed, generated = {}, []
    for c in sorted(synced, key=lambda c: _dur_gap(c, duration_ms))[:MAX_TIMED_PARSE]:
        st, ln = build_lyrics(c, duration_ms, True)
        if st not in (WORD_SYNCED, LINE_SYNCED):
            continue
        if is_generated(ln):  # evenly spaced fake timestamps: text only
            generated.append(c)
            if dbg is not None:
                dbg.append(f"#{c.id}: generated (evenly spaced) timestamps -> not used for timing")
            continue
        parsed[c.id] = (c, st, ln)
    if not parsed:
        if generated:  # only fake-timed records: show the right text, without pretending timing
            c = generated[0]
            st, ln = build_lyrics(c, duration_ms, False)
            return st, ln, c, {"lrc_duration_ms": None, "timing_disagree": False, "generated_timing": True}
        return None
    base, st_b, ln_b = min(parsed.values(), key=lambda t: _dur_gap(t[0], duration_ms))
    disagree = False
    word_pick = None
    for c, st, ln in parsed.values():
        if c.id == base.id:
            continue
        ag = timing_agreement(ln_b, ln)
        if ag is None:
            continue
        pairs, med, mad = ag
        if dbg is not None:
            dbg.append(f"timing #{c.id} vs base #{base.id}: median {med:+.0f} ms MAD {mad:.0f} ms "
                       f"({len(pairs)}/{len(ln_b)} lines)")
        if abs(med) > DISAGREE_MS:
            disagree = True
        if st_b == WORD_SYNCED or st != WORD_SYNCED or word_pick is not None:
            continue
        if agrees(med, mad):
            word_pick = (WORD_SYNCED, ln, c)
        elif consistent(mad):
            rt = retime_words(ln_b, ln, pairs)
            if rt is not None:
                word_pick = (WORD_SYNCED, rt, base)
                if dbg is not None:
                    dbg.append(f"re-timed words of #{c.id} onto #{base.id} lines")
    hints = {"lrc_duration_ms": int(base.duration_s * 1000) if base.duration_s else None,
             "timing_disagree": disagree,
             "alternatives": timing_alternatives(parsed, base.id, decision.score)}
    if word_pick is not None:
        return (*word_pick, hints)
    return st_b, ln_b, base, hints
_RANK = {WORD_SYNCED: 5, LINE_SYNCED: 4, UNSYNCED: 3, INSTRUMENTAL: 2, NOT_FOUND: 0}


def _promised_rank(c: Candidate, timed: bool) -> int:
    if c.instrumental:
        return _RANK[INSTRUMENTAL]
    if not timed:
        return _RANK[UNSYNCED]
    if c.has_word_sync:
        return _RANK[WORD_SYNCED]
    if c.synced_lyrics or c.lyricsfile:
        return _RANK[LINE_SYNCED]
    return _RANK[UNSYNCED]
