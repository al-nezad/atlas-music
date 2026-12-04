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
from .models import ERROR, NOT_FOUND, Candidate, LookupOutcome, QueryPlan
from .normalize import build_plan, norm
from .parser import build_lyrics

log = logging.getLogger("starlyrics.backend.lookup")

MAX_REQUESTS = 4


def _steps(plan: QueryPlan, duration_ms: int | None):
    p = plan.primary
    steps = []
    if not plan.video_like and duration_ms:
        steps.append(("get", dict(artist=p.artist, title=p.title, duration_s=round(duration_ms / 1000))))
    steps.append(("search", dict(track_name=p.title, artist_name=p.artist)))
    steps.append(("search", dict(q=f"{p.artist} {p.title}".strip())))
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
        made += 1
        try:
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
    c = decision.accepted
    status, lines = build_lyrics(c, duration_ms, decision.timed)
    match = {"lrclib_id": c.id, "artist": c.artist_name, "title": c.track_name, "score": round(decision.score, 3)}
    return LookupOutcome(status, lines, match, requests_made=made, debug=dbg)
