"""Offline evaluation of the global aligner on stored features (EVAL.md format).

    python -m backend.align.evaluate <features.npz> <lrc.json> [--ref-offset-ms N | --ref ref.json |
                                     --ref-pair CASE_A] [--case CASE] [--prefixes 15,25,40,60] [--json]
    python -m backend.align.evaluate --all [live.jsonl]   -> running table .eval/results/align_eval.md

<lrc.json>: a lyrics.loaded payload, {"lines": [...]}, a bare list of lines, an LRCLIB record
(`syncedLyrics`), or the QA harness's live.jsonl. For a .jsonl file the row whose `features` matches the npz
name (or --case) is used; its lines are [start_ms, end_ms, text_hash, n_words] (no lyric text is stored).

Reference (media-time line starts) for the error table:
  --ref-offset-ms N   reference = LRC start + N for every line (e.g. 0 for an album-timed audio upload)
  --ref ref.json      list of media start ms per line (null = unknown), or [{"start_ms": ...}, ...]
  --ref-pair CASE_A   QA's B3 reference: CASE_A's album LRC mapped into this media by local audio-to-audio
                      alignment windows (tools.eval.features.local_windows / ref_time, read-only reuse)
Without a reference only the alignment itself is printed.

Prints line-start errors (predicted - reference) for: the raw LRC, the engine's segment mapping (what
`sync.auto` would show: one offset per segment, 0 where rejected), and the engine's per-line refinement.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

from .engine import Params, align
from .features import load_npz
from .template import build_template, lines_from_json

ROOT = Path(__file__).resolve().parents[2]


def _rows(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip().startswith("{")]


def _jsonl_row(path: Path, npz: Path, case: str | None) -> dict:
    rows = _rows(path)
    for r in rows:
        if (case and r.get("case") == case) or (not case and r.get("features") == npz.name):
            return r
    raise SystemExit(f"no row for {case or npz.name} in {path}")


def _lines_from_row(row: dict) -> list[dict]:
    out = []
    for st, en, h, nw in (row.get("lyrics") or {}).get("lines") or []:
        if st is None:
            continue
        out.append({"start_ms": st, "end_ms": en, "text": " ".join(["w"] * int(nw)) if nw else None,
                    "hash": h, "words": []})
    return out


_CACHE_INDEX: dict | None = None


def lines_from_cache(lrclib_id, cache: Path = ROOT / ".eval" / "lrclib_cache") -> list[dict] | None:
    """Full lines (text + word times when the record has a lyricsfile) for an LRCLIB id from the QA cache."""
    global _CACHE_INDEX
    import gzip
    if lrclib_id is None or not cache.exists():
        return None
    if _CACHE_INDEX is None:
        _CACHE_INDEX = {}
        for p in cache.rglob("*.json.gz"):
            try:
                d = json.loads(gzip.open(p).read())
            except Exception:
                continue
            stack = [d]
            while stack:
                o = stack.pop()
                if isinstance(o, dict):
                    if "id" in o and ("syncedLyrics" in o or "lyricsfile" in o):
                        _CACHE_INDEX.setdefault(str(o["id"]), o)
                    stack.extend(o.values())
                elif isinstance(o, list):
                    stack.extend(o)
    rec = _CACHE_INDEX.get(str(lrclib_id))
    if rec is None:
        return None
    from ..parser import parse_lrc as parse_lrc_full, parse_lyricsfile
    try:
        if isinstance(rec.get("lyricsfile"), str) and rec.get("lyricsfile"):
            status, lines = parse_lyricsfile(rec["lyricsfile"])
            if lines and any(l.get("start_ms") is not None for l in lines):
                return lines
        if isinstance(rec.get("syncedLyrics"), str):
            return parse_lrc_full(rec["syncedLyrics"])
    except Exception:
        return None
    return None


def lrc_duration_from_cache(lrclib_id) -> float | None:
    lines_from_cache(lrclib_id)  # builds the index
    rec = (_CACHE_INDEX or {}).get(str(lrclib_id))
    try:
        return float(rec.get("duration")) if rec and rec.get("duration") else None
    except (TypeError, ValueError):
        return None


def load_lines(path: Path, npz: Path, case: str | None):
    if path.suffix == ".jsonl":
        row = _jsonl_row(path, npz, case)
        full = lines_from_cache(((row.get("lyrics") or {}).get("match") or {}).get("lrclib_id"))
        hashed = _lines_from_row(row)
        # the cached record must be the one the app showed (same line starts)
        if full and [l["start_ms"] for l in full if l.get("start_ms") is not None][:5] ==                 [l["start_ms"] for l in hashed][:5]:
            return [l for l in full if l.get("start_ms") is not None and l.get("text")], row
        return hashed, row
    obj = json.loads(path.read_text(encoding="utf-8"))
    return lines_from_json(obj), None


def ref_from_pair(row_b: dict, case_a: str, live_jsonl: Path, feat_dir: Path) -> list:
    """Per line of b: reference media ms from QA's local-window audio-to-audio alignment (or None)."""
    sys.path.insert(0, str(ROOT))
    from tools.eval.b3_score import lcs_pairs  # noqa: E402  (QA-owned; read-only reuse)
    from tools.eval.features import align as aa_align, local_windows, ref_time  # noqa: E402
    row_a = next(r for r in _rows(live_jsonl) if r.get("case") == case_a)

    def lf(name):
        d = np.load(feat_dir / name)
        return {k: d[k] for k in d.files}, float(d["t0_media_ms"])

    fa, ta = lf(row_a["features"])
    fb, tb = lf(row_b["features"])
    al = aa_align(fa, fb, ta, tb)
    wins = local_windows(fa, fb, ta, tb)
    la = [l for l in row_a["lyrics"]["lines"] if l[0] is not None]
    lb = [l for l in row_b["lyrics"]["lines"] if l[0] is not None]
    pairs = lcs_pairs([l[2] for l in la], [l[2] for l in lb], [l[0] for l in la], [l[0] for l in lb],
                      al["delta_s"] * 1000)
    ref = [None] * len(lb)
    for i, j in pairs:
        ref[j] = ref_time(la[i][0], wins)
    return ref


def stats(e: list[float]) -> dict:
    if not e:
        return {"n": 0}
    a = np.abs(np.asarray(e, dtype=float))
    return {"n": len(e), "mae": round(float(a.mean())), "p50": round(float(np.median(a))),
            "p90": round(float(np.percentile(a, 90))), "bias": round(float(np.median(e))),
            "w100": round(100 * float((a <= 100).mean()), 1), "w200": round(100 * float((a <= 200).mean()), 1),
            "w300": round(100 * float((a <= 300).mean()), 1)}


def predictions(res, starts_s: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(segment-mapped media starts, refined media starts) in ms; rejected / unlocked lines keep offset 0."""
    seg_pred = starts_s * 1000.0
    ref_pred = np.full(starts_s.size, np.nan)
    if res.ok:
        for s in res.segments:
            if not s.locked:
                continue
            for i in range(s.first, s.last + 1):
                if res.line_deleted[i]:
                    continue
                seg_pred[i] = (starts_s[i] + s.offset_at(starts_s[i])) * 1000
                if np.isfinite(res.line_refined[i]):
                    ref_pred[i] = (starts_s[i] + res.line_refined[i]) * 1000
    return seg_pred, ref_pred


def evaluate(npz: Path, lrc: Path, *, case=None, ref_offset_ms=None, ref_json=None, ref_pair=None,
             prefixes=(15, 25, 40, 60, 80), params: Params | None = None, media_duration_s=None) -> dict:
    feats = load_npz(npz)
    lines, row = load_lines(lrc, npz, case)
    tpl = build_template(lines)
    if media_duration_s is None and row:
        md = (row.get("gsmtc") or {}).get("duration_ms")
        media_duration_s = md / 1000 if md else None
    db = feats["vocal_db"]
    # frames before the capture started / after it ended are unknown, not silence
    db = np.where(db <= -119.0, np.nan, db)
    feats["vocal_db"] = db
    res = align(feats, template=tpl, media_duration_s=media_duration_s, params=params)
    out = {"features": npz.name, "lines": tpl.n, "media_duration_s": media_duration_s, "result": res.summary()}

    # progressive: how the estimate evolves as audio arrives (seconds of capture)
    prog = []
    t0 = feats["t0"]
    for p in prefixes:
        n = int(p * feats["fps"])
        if n >= db.size:
            break
        g = dict(feats, vocal_db=np.concatenate([db[:n], np.full(db.size - n, np.nan)]))
        r = align(g, template=tpl, media_duration_s=media_duration_s, params=params)
        s = r.segment_at_media(t0 + p)
        prog.append({"capture_s": p, "ok": r.ok, "conf": round(r.conf, 3),
                     "offset_ms": None if s is None else int(round(s.offset_at(t0 + p - s.a) * 1000))})
    out["progressive"] = prog

    ref = None
    if ref_offset_ms is not None:
        ref = [l["start_ms"] + ref_offset_ms for l in sorted(lines, key=lambda l: l["start_ms"])]
    elif ref_json:
        obj = json.loads(Path(ref_json).read_text(encoding="utf-8"))
        ref = [(x.get("start_ms") if isinstance(x, dict) else x) for x in obj]
    elif ref_pair:
        if row is None:
            raise SystemExit("--ref-pair needs the live.jsonl as <lrc.json>")
        ref = ref_from_pair(row, ref_pair, lrc, npz.parent)
    if ref is not None:
        starts_s = tpl.starts
        seg_pred, ref_pred = predictions(res, starts_s)
        cap0, cap1 = t0 * 1000, (t0 + db.size / feats["fps"]) * 1000
        e_raw, e_seg, e_ref, e_best = [], [], [], []
        table = []
        for i, r in enumerate(ref[: tpl.n]):
            if r is None:
                continue
            inside = cap0 <= r <= cap1
            raw = starts_s[i] * 1000 - r
            seg = seg_pred[i] - r
            rf = ref_pred[i] - r if np.isfinite(ref_pred[i]) else None
            table.append([i, round(starts_s[i] * 1000), round(r), round(raw), round(seg),
                          None if rf is None else round(rf), inside])
            e_raw.append(raw)
            e_seg.append(seg)
            e_best.append(rf if rf is not None else seg)
            if rf is not None:
                e_ref.append(rf)
        out["errors"] = {"lrc_raw": stats(e_raw), "engine_segments": stats(e_seg),
                         "engine_refined_or_segment": stats(e_best), "engine_refined_only": stats(e_ref)}
        out["table"] = table
    return out


# Known vocal-onset references (QA measurements: median vocal onset - LRC line start, ms) by LRCLIB id.
# Audio uploads without one are compared to nothing (the LRC itself is not ground truth).
VOCAL_REF_MS = {5512759: 250}   # Blinding Lights, QA verify_weeknd_audio_v1 (9 lines)
# QA verification captures without a live.jsonl row: lyrics taken from the named row (same upload)
EXTRA_CASES = {"verify_weeknd_audio": "the_weeknd_blinding_lights__audio__fHI8X4OXluQ"}


def _truth(results_dir: Path) -> dict:
    """QA per-case vocal-onset reference (b3_audio_truth.jsonl): median(vocal onset - shown line start)."""
    out = {}
    cmp_ = results_dir / "b3_compare.jsonl"  # QA's reconciled references (audio-to-audio wins for MVs)
    if cmp_.exists():
        for r in _rows(cmp_):
            ref = r.get("ref") or {}
            if ref.get("required") is not None:
                out[r["case"]] = (float(ref["required"]), ref.get("mad", ref.get("line_spread_ms")), ref.get("n"))
        if out:
            return out
    f = results_dir / "b3_audio_truth.jsonl"
    if f.exists():
        for r in _rows(f):
            po = r.get("payload_onset") or {}
            if po.get("median_ms") is not None:
                out[r["case"]] = (float(po["median_ms"]), po.get("mad_ms"), po.get("n"))
    return out


def scan(feats: dict, tpl, md, step: float = 8.0, params: Params | None = None, ld: float | None = None) -> dict:
    """Replay the capture at the live cadence: first provisional / locked capture time and final state."""
    db = feats["vocal_db"]
    from .live import AlignLive
    hold = AlignLive("shadow")
    hold._held = None
    out = {"prov_s": None, "lock_s": None, "final": None, "final_state": "measuring", "states": []}
    p = 2 * step
    while True:
        n = min(db.size, int(p * feats["fps"]))
        g = dict(feats, vocal_db=np.concatenate([db[:n], np.full(db.size - n, np.nan)]))
        r = align(g, template=tpl, media_duration_s=md, lrc_duration_s=ld, params=params)
        hold._hold(r)  # same lock hysteresis as the live runner
        t = feats["t0"] + n / feats["fps"]
        sl = r.segment_at_media(t)
        sp = sl or r.segment_at_media(t, provisional=True)
        st = "locked" if sl else ("provisional" if sp else "measuring")
        off = None if sp is None else int(round(sp.offset_at(t - sp.a) * 1000))
        out["states"].append((round(p), st, off))
        if sp is not None and out["prov_s"] is None:
            out["prov_s"] = round(p)
        if sl is not None and out["lock_s"] is None:
            out["lock_s"] = round(p)
        out["final"], out["final_state"] = off, st
        if n >= db.size:
            break
        p += step
    return out


def table_all(live_jsonl: Path, out_md: Path | None, params: Params | None = None) -> str:
    """Running table: every live case with a feature file, engine (live-cadence replay) vs legacy vs QA's
    vocal-onset reference (b3_audio_truth.jsonl payload_onset median: vocal onset - shown line start)."""
    feat_dir = live_jsonl.parent.parent / "features"
    truth = _truth(live_jsonl.parent)
    rows = [r for r in _rows(live_jsonl) if r.get("features") and (feat_dir / r["features"]).exists()
            and (r.get("lyrics") or {}).get("lines")]
    L = ["# Global aligner (backend/align) vs legacy AutoSync on live feature files", "",
         "Generated by `python -m backend.align.evaluate --all`. Offsets in ms (positive = lyrics later). "
         "Reference = QA's reconciled required offset (`b3_compare.jsonl`: vocal onsets for audio uploads, "
         "audio-to-audio alignment for MVs; MAD / line spread in brackets), else `b3_audio_truth.jsonl`. Engine = live-cadence replay (8 s steps) "
         "of the capture; `prov@` / `lock@` = seconds after the first sung line (estimated from the reference) "
         "when the engine first shows a provisional / locked offset. Errors = |offset - reference|; "
         "a rejected engine shows offset 0.", "",
         "| case | kind | lrc | reference | legacy | err legacy | engine final | state | err engine | prov@ | lock@ |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    agg = {"audio": [], "mv": []}
    for r in rows:
        npz = feat_dir / r["features"]
        kind = r.get("kind")
        lrc_id = ((r.get("lyrics") or {}).get("match") or {}).get("lrclib_id")
        try:
            feats = load_npz(npz)
            feats["vocal_db"] = np.where(feats["vocal_db"] <= -119.0, np.nan, feats["vocal_db"])
            lines, _ = load_lines(live_jsonl, npz, r["case"])
            tpl = build_template(lines)
            md = ((r.get("gsmtc") or {}).get("duration_ms") or 0) / 1000 or None
            sc = scan(feats, tpl, md, params=params, ld=lrc_duration_from_cache(lrc_id))
        except Exception as e:  # keep the table going
            L.append(f"| {r['case']} | {kind} | {lrc_id} | | | | error {type(e).__name__} | | | | |")
            continue
        ref = truth.get(r["case"])
        leg = r.get("auto_final") or {}
        leg_off = int(leg.get("offset_ms", 0)) if leg.get("state") == "locked" else 0
        eng_off = sc["final"] if sc["final_state"] in ("locked", "provisional") else 0
        first = None
        if ref is not None and tpl.n:
            first = tpl.starts[0] + ref[0] / 1000 - feats["t0"]
        rel = lambda x: "-" if x is None else (f"{x - first:.0f}" if first is not None else f"{x}c")
        e_leg = None if ref is None else abs(leg_off - ref[0])
        e_eng = None if ref is None else abs(eng_off - ref[0])
        if ref is not None:
            agg.setdefault(kind, []).append((e_leg, e_eng, sc["lock_s"] is not None, sc["prov_s"] is not None,
                                             None if sc["lock_s"] is None or first is None else sc["lock_s"] - first,
                                             None if sc["prov_s"] is None or first is None else sc["prov_s"] - first,
                                             leg.get("state") == "locked"))
        L.append(f"| {r['case']} | {kind} | {lrc_id} | {'n/a' if ref is None else '%+.0f (%s)' % (ref[0], ref[1])} | "
                 f"{leg_off:+d} {leg.get('state', '')[:4]} | {'n/a' if e_leg is None else round(e_leg)} | "
                 f"{eng_off:+d} | {sc['final_state'][:4]} | {'n/a' if e_eng is None else round(e_eng)} | "
                 f"{rel(sc['prov_s'])} | {rel(sc['lock_s'])} |")
    L += ["", "Summary (cases with a reference):", ""]
    for kind, v in agg.items():
        if not v:
            continue
        el = [x[0] for x in v]
        ee = [x[1] for x in v]
        lt = [x[4] for x in v if x[4] is not None]
        pt = [x[5] for x in v if x[5] is not None]
        L.append(f"- {kind}: n={len(v)} | legacy lock {sum(x[6] for x in v)}/{len(v)}, MAE {np.mean(el):.0f} ms | "
                 f"engine lock {sum(x[2] for x in v)}/{len(v)} (prov {sum(x[3] for x in v)}/{len(v)}), "
                 f"MAE {np.mean(ee):.0f} ms | engine time-to-lock median "
                 f"{'n/a' if not lt else '%.0f s' % np.median(lt)}, time-to-provisional median "
                 f"{'n/a' if not pt else '%.0f s' % np.median(pt)} (after first sung line)")
    L += ["", "Quarantined v0 files (`features_v0_INVALID_gapbug`) are not used.", ""]
    text = "\n".join(L) + "\n"
    if out_md:
        out_md.write_text(text, encoding="utf-8")
    return text


def main(argv=None) -> int:
    if argv is None and len(sys.argv) > 1 and sys.argv[1] == "--all":
        live = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / ".eval" / "results" / "live.jsonl"
        print(table_all(live, live.parent / "align_eval.md"))
        return 0
    ap = argparse.ArgumentParser(prog="python -m backend.align.evaluate", description=__doc__.split("\n\n")[0])
    ap.add_argument("features")
    ap.add_argument("lrc")
    ap.add_argument("--case")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ref-offset-ms", type=float)
    g.add_argument("--ref")
    g.add_argument("--ref-pair")
    ap.add_argument("--prefixes", default="15,25,40,60,80")
    ap.add_argument("--media-duration-s", type=float)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--table", action="store_true", help="print the per-line error table")
    a = ap.parse_args(argv)
    out = evaluate(Path(a.features), Path(a.lrc), case=a.case, ref_offset_ms=a.ref_offset_ms, ref_json=a.ref,
                   ref_pair=a.ref_pair, prefixes=tuple(float(x) for x in a.prefixes.split(",") if x),
                   media_duration_s=a.media_duration_s)
    if a.json:
        print(json.dumps(out))
        return 0
    r = out["result"]
    print(f"{out['features']}: {out['lines']} lines, media {out['media_duration_s']} s")
    print(f"  result: {r['reason']} conf={r['conf']} rate={r['rate']} covered={r['covered_s']} s "
          f"deleted={r['deleted']} ({r['ms']} ms)")
    for s in r["segments"]:
        print(f"    seg lines {s['lines'][0]:>3}-{s['lines'][1]:<3} offset {s['offset_ms']:+6d} ms conf {s['conf']:.2f} "
              f"n_obs {s['n_obs']:>2} z {s['z']:5.2f} margin {s['margin']:.2f} prom {s['prom']}")
    print("  progressive: " + "  ".join(f"{p['capture_s']:.0f}s:{'LOCK' if p['ok'] else '-'}"
                                        f"{'' if p['offset_ms'] is None else ' %+d' % p['offset_ms']}"
                                        for p in out["progressive"]))
    if "errors" in out:
        for k, v in out["errors"].items():
            print(f"  {k:28s} {v}")
        if a.table:
            print("  line  lrc_ms   ref_ms   raw    seg   refined  in_capture")
            for row in out["table"]:
                print("  " + " ".join(f"{x!s:>7}" for x in row))
    return 0


if __name__ == "__main__":
    sys.exit(main())
