"""B1 -- word-timing estimator benchmark (offline after fetch; no audio).

  python -m tools.eval.b1 fetch            # LRCLIB /api/search?track_name&artist_name per song (cached)
  python -m tools.eval.b1 build            # -> .eval/b1_cases.json (one word-synced record per song)
  python -m tools.eval.b1 score [--variant lrc|lf] [--overrides cfg.json]

Ground truth: lyricsfile words[].start_ms of one hasWordSync record per song. Estimator input = what the
renderer gets for a line_synced song: line text + start_ms + end_ms. Two input variants:
  lrc: lyricsfile line start, end = next line start (what an LRC-derived line_synced payload carries)
  lf : lyricsfile line start/end_ms (line_synced records that carry a lyricsfile without words)
Line starts come from the lyricsfile itself: many records' syncedLyrics disagree with their own lyricsfile
by 0.3-2 s, so pairing words with LRC lines would mix two timings.
Lines whose whitespace tokens differ from the truth words are skipped (skip rate reported).
Metrics on all words and excluding each line's first word (whose time is the real line start).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

from tools.eval.lrc import EVAL_DIR, ROOT, CachedClient
from tools.eval.metrics import split_of, summarize, tokens_match, word_tokens
from backend.lrclib import parse_record
from backend.matcher import artist_sim, candidate_parts, title_sim
from backend.normalize import norm
from backend.parser import parse_lrc, parse_lyricsfile

HERE = Path(__file__).resolve().parent
CASES = EVAL_DIR / "b1_cases.json"
NODE = "node"


def load_songs():
    return json.loads((HERE / "songs.json").read_text(encoding="utf-8"))


def song_rows(cli, s):
    """Raw search rows for a song (from cache when offline)."""
    try:
        rows = cli.raw_search(track_name=s["title"], artist_name=s["artist"])
    except Exception:
        return None
    return rows if isinstance(rows, list) else None


def same_song_cands(rows, s):
    out = []
    for row in rows or []:
        c = parse_record(row)
        if c is None or c.instrumental:
            continue
        t, a, _ = candidate_parts(c)
        if title_sim(s["title"], t) >= 0.9 and artist_sim(s["artist"], a) >= 0.85:
            out.append(c)
    return out


def cmd_fetch(args):
    cli = CachedClient()
    songs = load_songs()
    for i, s in enumerate(songs):
        rows = song_rows(cli, s)
        if (i + 1) % 50 == 0:
            print(f"[{i + 1}/{len(songs)}] net req {cli.misses} cache hits {cli.hits}", flush=True)
    print(f"done: {len(songs)} songs, net req {cli.misses}")


def build_case(c, variant_lines_lrc):
    """Pair lyricsfile word lines with production line_synced inputs. Returns (lines, stats)."""
    st, lf_lines = parse_lyricsfile(c.lyricsfile, int(c.duration_s * 1000) if c.duration_s else None)
    if st != "word_synced":
        return None
    lrc = variant_lines_lrc
    by_start = defaultdict(list)
    for l in lrc or []:
        by_start[norm(l["text"])].append(l)
    out, skipped = [], 0
    for k, l in enumerate(lf_lines):
        nx_end = lf_lines[k + 1]["start_ms"] if k + 1 < len(lf_lines) else l["end_ms"]
        truth = [w["start_ms"] for w in l["words"]]
        ttoks = [w["text"] for w in l["words"]]
        if not tokens_match(word_tokens(l["text"]), ttoks):
            skipped += 1
            continue
        # matching LRC line: same normalized text, start within 60 ms
        m = None
        for cand in by_start.get(norm(l["text"]), []):
            if abs(cand["start_ms"] - l["start_ms"]) <= 100:
                m = cand
                break
        out.append({"text": l["text"], "lf_start": l["start_ms"], "lf_end": l["end_ms"],
                    "nx_end": max(nx_end, l["start_ms"] + 1),
                    "lrc_start": m["start_ms"] if m else None, "lrc_end": m["end_ms"] if m else None,
                    "truth": truth})
    return out, skipped


MIN_LRC_MATCH = 0.7
MAX_TINY_GAP_FRAC = 0.10


def record_quality(lines) -> tuple[bool, str]:
    """A word-sync record is usable as ground truth only if its lyricsfile lines are the same lines as its
    own syncedLyrics (>= 70 % matched by text and start within 100 ms) and its word gaps are plausible
    (<= 10 % of consecutive word gaps under 40 ms; junk records pack words 30 ms apart)."""
    if not lines:
        return False, "empty"
    gaps = [b - a for l in lines for a, b in zip(l["truth"], l["truth"][1:])]
    if gaps and sum(g < 40 for g in gaps) / len(gaps) > MAX_TINY_GAP_FRAC:
        return False, "tiny_gaps"
    return True, "ok"


def cmd_build(args):
    cli = CachedClient(offline=True)
    songs = load_songs()
    cases, stats = [], defaultdict(int)
    for s in songs:
        rows = song_rows(cli, s)
        if rows is None:
            stats["no_cache"] += 1
            continue
        cands = same_song_cands(rows, s)
        ws = [c for c in cands if c.has_word_sync and c.lyricsfile]
        if not cands:
            stats["no_same_song"] += 1
            continue
        if not ws:
            stats["no_word_sync"] += 1
            continue
        # one record per song: the word-synced record with the most common (rounded) duration
        durs = defaultdict(int)
        for c in ws:
            durs[round(c.duration_s or 0)] += 1
        ws.sort(key=lambda c: (-durs[round(c.duration_s or 0)], c.id))
        built = None
        reasons = []
        for c in ws[:8]:
            try:
                lrc = parse_lrc(c.synced_lyrics, int(c.duration_s * 1000) if c.duration_s else None) \
                    if c.synced_lyrics else None
                r = build_case(c, lrc)
            except Exception:
                r = None
            if r and r[0]:
                ok, why = record_quality(r[0])
                reasons.append(why)
                if ok:
                    built = (c, r)
                    break
        if built is None:
            stats["word_sync_unusable"] += 1
            for why in reasons:
                stats["rejected_record_" + why] += 1
            continue
        c, (lines, skipped) = built
        stats["cases"] += 1
        stats["lines_kept"] += len(lines)
        stats["lines_skipped_tokens"] += skipped
        cases.append({"artist": s["artist"], "title": s["title"], "split": split_of(s["artist"], s["title"]),
                      "record_id": c.id, "duration_s": c.duration_s, "lines": lines})
    CASES.write_text(json.dumps(cases), encoding="utf-8")
    print(json.dumps(stats, indent=1))
    print("dev", sum(c["split"] == "dev" for c in cases), "held", sum(c["split"] == "held" for c in cases))


def run_node(cases, variant, configs=None):
    """configs: None (shipped estimate.js) or list of override dicts -> list of predictions per config."""
    tmp = EVAL_DIR / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    inp = []
    for c in cases:
        ls = []
        for l in c["lines"]:
            if variant == "lrc":  # LRC-like: end = next line start
                s, e = l["lf_start"], l["nx_end"]
            else:
                s, e = l["lf_start"], l["lf_end"]
            ls.append({"text": l["text"], "start_ms": s, "end_ms": e})
        inp.append({"lines": ls})
    (tmp / "b1_in.json").write_text(json.dumps(inp), encoding="utf-8")
    args = [NODE, str(HERE / "est_runner.mjs"), str(tmp / "b1_in.json"), str(tmp / "b1_out.json")]
    if configs is not None:
        (tmp / "b1_cfg.json").write_text(json.dumps({"configs": configs}), encoding="utf-8")
        args.append(str(tmp / "b1_cfg.json"))
    subprocess.run(args, check=True, cwd=ROOT)
    out = json.loads((tmp / "b1_out.json").read_text(encoding="utf-8"))
    return out if configs is not None else [out]


def errors(cases, preds, variant):
    """-> dict of lists: err (all words), err_nf (excl. first word), w/w_nf (1/n per song), per-song MAE."""
    r = {"err": [], "w": [], "err_nf": [], "w_nf": [], "song_mae": [], "line_used": 0, "line_absent": 0}
    for c, p in zip(cases, preds):
        e_all, e_nf = [], []
        for l, ps in zip(c["lines"], p):
            s = l["lf_start"]
            if s is None:
                r["line_absent"] += 1
                continue
            if len(ps) != len(l["truth"]):
                r["line_absent"] += 1
                continue
            r["line_used"] += 1
            d = [pp - tt for pp, tt in zip(ps, l["truth"])]
            e_all += d
            e_nf += d[1:]
        if e_all:
            r["err"] += e_all
            r["w"] += [1.0 / len(e_all)] * len(e_all)
            r["song_mae"].append(float(np.mean(np.abs(e_all))))
        if e_nf:
            r["err_nf"] += e_nf
            r["w_nf"] += [1.0 / len(e_nf)] * len(e_nf)
    return r


def report(cases, preds, variant):
    out = {}
    for split in ("dev", "held"):
        idx = [i for i, c in enumerate(cases) if c["split"] == split]
        r = errors([cases[i] for i in idx], [preds[i] for i in idx], variant)
        out[split] = {
            "songs": len(r["song_mae"]), "lines": r["line_used"],
            "all_words_song_weighted": summarize(r["err"], r["w"]),
            "excl_first_song_weighted": summarize(r["err_nf"], r["w_nf"]),
            "excl_first_word_pooled": summarize(r["err_nf"]),
        }
    return out


def cmd_score(args):
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    configs = json.loads(Path(args.overrides).read_text()) if args.overrides else None
    preds = run_node(cases, args.variant, configs)
    for k, p in enumerate(preds):
        print(json.dumps({"config": configs[k] if configs else "shipped", "variant": args.variant,
                          **report(cases, p, args.variant)}))


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fetch")
    sub.add_parser("build")
    sp = sub.add_parser("score")
    sp.add_argument("--variant", default="lrc", choices=["lrc", "lf"])
    sp.add_argument("--overrides")
    args = ap.parse_args(argv)
    {"fetch": cmd_fetch, "build": cmd_build, "score": cmd_score}[args.cmd](args)


if __name__ == "__main__":
    main()
