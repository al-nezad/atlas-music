"""B2 -- version selection benchmark (LRCLIB metadata, no audio).

  python -m tools.eval.b2 run [--offline]   -> .eval/results/b2.jsonl + printed summary

Per song: same-song synced candidates from the cached /api/search?track_name&artist_name response, parsed
with the backend parser, de-duplicated (identical line-start sequences), then clustered greedily by
line-timing agreement (backend timing.timing_agreement + agrees(): |median Δ| <= 250 ms, MAD <= 150 ms).
For every cluster, the real `lookup()` is replayed with media duration = that cluster's median duration
(source "Spotify.exe": non-video path, /api/get first) through the cached LRCLIB client; the returned
lines are checked for timing agreement with that cluster ("timing-consistent").
Assumption: LRCLIB responses are the cached ones (search) or fetched once and cached (/api/get, extra
searches) -- the replay sees exactly what production would have seen at fetch time.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict

from tools.eval.lrc import EVAL_DIR, CachedClient
from tools.eval.b1 import load_songs, same_song_cands, song_rows
from backend.lookup import lookup
from backend.parser import build_lyrics
from backend.timing import agrees, timing_agreement

RES = EVAL_DIR / "results"


def cluster_song(cands):
    recs, seen = [], {}
    for c in cands:
        if not (c.synced_lyrics or c.lyricsfile):
            continue
        dur = int(c.duration_s * 1000) if c.duration_s else None
        try:
            st, lines = build_lyrics(c, dur, True)
        except Exception:
            continue
        if st not in ("word_synced", "line_synced") or len(lines) < 4:
            continue
        sig = tuple(l["start_ms"] // 10 for l in lines)
        if sig in seen:
            seen[sig]["ids"].append(c.id)
            seen[sig]["durs"].append(c.duration_s)
            seen[sig]["word"] |= st == "word_synced"
            continue
        r = {"ids": [c.id], "durs": [c.duration_s], "lines": lines, "word": st == "word_synced"}
        seen[sig] = r
        recs.append(r)
    clusters = []
    for r in recs:
        for cl in clusters:
            ag = timing_agreement(cl["rep"]["lines"], r["lines"])
            if ag is not None and agrees(ag[1], ag[2]):
                cl["members"].append(r)
                break
        else:
            clusters.append({"rep": r, "members": [r]})
    out = []
    for cl in clusters:
        durs = [d for m in cl["members"] for d in m["durs"] if d]
        out.append({"rep": cl["rep"], "n_records": sum(len(m["ids"]) for m in cl["members"]),
                    "ids": [i for m in cl["members"] for i in m["ids"]],
                    "dur_med": statistics.median(durs) if durs else None,
                    "dur_min": min(durs) if durs else None, "dur_max": max(durs) if durs else None,
                    "word": any(m["word"] for m in cl["members"])})
    out.sort(key=lambda c: -c["n_records"])
    return out


def cluster_offset(a, b):
    ag = timing_agreement(a["rep"]["lines"], b["rep"]["lines"])
    return None if ag is None else round(ag[1])


def run(args):
    cli = CachedClient(offline=args.offline)
    songs = load_songs()
    RES.mkdir(parents=True, exist_ok=True)
    out = open(RES / "b2.jsonl", "w", encoding="utf-8")
    for si, s in enumerate(songs):
        rows = song_rows(cli, s)
        rec = {"artist": s["artist"], "title": s["title"]}
        if rows is None:
            rec["state"] = "no_cache"
            out.write(json.dumps(rec) + "\n")
            continue
        cands = same_song_cands(rows, s)
        rec["n_rows"], rec["n_same_song"] = len(rows), len(cands)
        if not rows:
            rec["state"] = "lrclib_empty"
        elif not cands:
            rec["state"] = "no_same_song_rows"
        clusters = cluster_song(cands)
        all_durs = [c.duration_s for c in cands if c.duration_s]
        rec["dur_spread_s"] = round(max(all_durs) - min(all_durs), 2) if all_durs else None
        rec["clusters"] = [{"n": c["n_records"], "dur_med": c["dur_med"], "dur_min": c["dur_min"],
                            "dur_max": c["dur_max"], "word": c["word"],
                            "offset_vs_main_ms": cluster_offset(clusters[0], c) if k else 0}
                           for k, c in enumerate(clusters)]
        rec["trials"] = []
        for k, cl in enumerate(clusters[:4]):
            if not cl["dur_med"]:
                continue
            dur_ms = int(round(cl["dur_med"] * 1000))
            try:
                o = lookup(s["artist"], s["title"], dur_ms, "Spotify.exe", cli, verbose=True)
            except Exception as e:
                rec["trials"].append({"cluster": k, "error": f"{type(e).__name__}"})
                continue
            t = {"cluster": k, "dur_ms": dur_ms, "status": o.status, "req": o.requests_made,
                 "match": (o.match or {}).get("lrclib_id"), "retimed": any("re-timed" in d for d in o.debug),
                 "disagree_hint": bool(o.hints.get("timing_disagree")),
                 "lrc_dur_ms": o.hints.get("lrc_duration_ms")}
            if o.status in ("word_synced", "line_synced") and o.lines:
                ag = timing_agreement(cl["rep"]["lines"], o.lines)
                t["agree_med_ms"] = None if ag is None else round(ag[1])
                t["agree_mad_ms"] = None if ag is None else round(ag[2])
                t["consistent"] = ag is not None and agrees(ag[1], ag[2])
                # does another cluster also claim this duration (ambiguous: duration cannot disambiguate)?
                t["ambiguous_dur"] = any(j != k and c2["dur_min"] is not None and
                                         c2["dur_min"] - 1 <= cl["dur_med"] <= c2["dur_max"] + 1
                                         for j, c2 in enumerate(clusters))
                # which cluster does the result belong to
                best = None
                for j, c2 in enumerate(clusters):
                    ag2 = timing_agreement(c2["rep"]["lines"], o.lines)
                    if ag2 is not None and agrees(ag2[1], ag2[2]):
                        best = j
                        break
                t["result_cluster"] = best
            rec["trials"].append(t)
        rec.setdefault("state", "ok")
        out.write(json.dumps(rec) + "\n")
        out.flush()
        if (si + 1) % 50 == 0:
            print(f"[{si + 1}/{len(songs)}] net req {cli.misses}", flush=True)
    out.close()
    summarize_b2()


def summarize_b2():
    recs = [json.loads(l) for l in (RES / "b2.jsonl").read_text(encoding="utf-8").splitlines()]
    n = len(recs)
    states = Counter(r.get("state") for r in recs)
    ncl = Counter(min(len(r.get("clusters") or []), 4) for r in recs if r.get("state") == "ok")
    multi = [r for r in recs if len(r.get("clusters") or []) >= 2]
    spreads = [r["dur_spread_s"] for r in recs if r.get("dur_spread_s") is not None]
    trials = [t for r in recs for t in r.get("trials", [])]
    st = Counter(t.get("status") for t in trials)
    timed = [t for t in trials if "consistent" in t]
    incons = [t for t in timed if not t["consistent"]]
    main_trials = [t for r in recs for t in r.get("trials", []) if t.get("cluster") == 0]
    nf_main = sum(1 for t in main_trials if t.get("status") == "not_found")
    # re-time opportunity: chosen base cluster has no word sync but some other cluster with word sync exists
    opp = ret = 0
    for r in recs:
        cls = r.get("clusters") or []
        for t in r.get("trials", []):
            k = t.get("cluster")
            if k is None or k >= len(cls) or "consistent" not in t:
                continue
            if not cls[k]["word"] and any(c["word"] for j, c in enumerate(cls) if j != k):
                opp += 1
                ret += t["status"] == "word_synced"
    offs = [abs(c["offset_vs_main_ms"]) for r in multi for c in r["clusters"][1:] if c["offset_vs_main_ms"] is not None]
    lines = [
        f"songs {n}; states {dict(states)}",
        f"clusters per song (ok songs): {dict(sorted(ncl.items()))}; songs with >=2 timing clusters: {len(multi)}",
        f"candidate duration spread s: median {statistics.median(spreads) if spreads else None}, "
        f"P90 {sorted(spreads)[int(0.9 * len(spreads))] if spreads else None}",
        f"|offset| of secondary clusters vs main (ms): median {statistics.median(offs) if offs else None}, "
        f">1 s: {sum(o > 1000 for o in offs)}/{len(offs)}",
        f"lookup trials {len(trials)}: statuses {dict(st)}",
        f"main-cluster trials not_found: {nf_main}/{len(main_trials)}",
        f"timed results inconsistent with the media-duration cluster: {len(incons)}/{len(timed)} "
        f"(of which ambiguous duration: {sum(1 for t in incons if t.get('ambiguous_dur'))})",
        f"word-sync re-time opportunities {opp}: delivered word_synced {ret} "
        f"(retimed flag {sum(1 for t in trials if t.get('retimed'))})",
    ]
    (RES / "b2_summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--offline", action="store_true")
    sub.add_parser("summary")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        run(a)
    else:
        summarize_b2()


if __name__ == "__main__":
    main()
