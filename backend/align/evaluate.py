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


def load_lines(path: Path, npz: Path, case: str | None):
    if path.suffix == ".jsonl":
        row = _jsonl_row(path, npz, case)
        return _lines_from_row(row), row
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


def table_all(live_jsonl: Path, out_md: Path | None, params: Params | None = None) -> str:
    """Running table over every live case with a feature file: legacy vs engine vs the reference.
    MV with a paired audio case -> QA local-window reference (per line). Audio case -> QA vocal-onset
    reference when known (VOCAL_REF_MS), else no error columns (the LRC is not ground truth)."""
    feat_dir = live_jsonl.parent.parent / "features"
    all_rows = _rows(live_jsonl)
    rows = [r for r in all_rows if r.get("features") and (feat_dir / r["features"]).exists()]
    for npz in sorted(feat_dir.glob("*.npz")):
        for prefix, src in EXTRA_CASES.items():
            row = next((x for x in all_rows if x.get("case") == src), None)
            if npz.name.startswith(prefix) and row is not None:
                rows.append(dict(row, case=npz.stem, features=npz.name, kind="audio", auto_final=None,
                                 _lyrics_case=src))
    by_song: dict = {}
    for r in rows:
        by_song.setdefault((r["song"]["artist"], r["song"]["title"]), []).append(r)
    L = ["# Global aligner (backend/align) vs legacy AutoSync on live feature files", "",
         "Generated by `python -m backend.align.evaluate --all`. Offsets in ms (positive = lyrics later). "
         "`new@end` = engine offset at the end of the capture (locked segment; `-` = rejected, so 0). "
         "`lock@` = capture seconds until the first lock (5 s prefix scan, no provisional rule). "
         "Errors = |line start shown - reference| (MAE / P90 over reference lines).", "",
         "| case | kind | lrc | legacy | new@end | conf | lock@ | segs | reference | MAE raw | MAE legacy | MAE new | P90 new |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        npz = feat_dir / r["features"]
        kind = r.get("kind")
        lrc_id = ((r.get("lyrics") or {}).get("match") or {}).get("lrclib_id")
        partner = None
        if kind == "mv":
            partner = next((x["case"] for x in by_song[(r["song"]["artist"], r["song"]["title"])]
                            if x.get("kind") == "audio" and not x.get("_lyrics_case")), None)
        vref = VOCAL_REF_MS.get(lrc_id) if kind == "audio" else None
        try:
            ev = evaluate(npz, live_jsonl, case=r.get("_lyrics_case") or r["case"],
                          ref_offset_ms=float(vref) if vref is not None else (None if partner else 0.0),
                          ref_pair=partner, prefixes=tuple(range(15, 125, 5)), params=params,
                          media_duration_s=((r.get("gsmtc") or {}).get("duration_ms") or 0) / 1000 or None)
        except Exception as e:  # keep the table going
            L.append(f"| {r['case']} | {kind} | {lrc_id} | | error {type(e).__name__} | | | | | | | | |")
            continue
        res = ev["result"]
        segs = [s for s in res["segments"] if s["conf"] >= (params or Params()).lock_conf]
        prog = ev["progressive"]
        lock_at = next((p["capture_s"] for p in prog if p["ok"]), None)
        last = prog[-1]["offset_ms"] if prog and prog[-1]["ok"] else None
        if res["ok"] and last is None:
            last = segs[-1]["offset_ms"] if segs else None
        leg = r.get("auto_final") or {}
        leg_s = f"{leg.get('offset_ms', 0):+d} {leg.get('state', '')[:4]}" if leg else "?"
        e = ev.get("errors") or {}
        raw, new = e.get("lrc_raw", {}), e.get("engine_segments", {})
        legacy_mae = None
        if ev.get("table") and leg.get("state") == "locked":
            legacy_mae = round(float(np.mean([abs(t[3] + leg["offset_ms"]) for t in ev["table"]])))
        if partner:
            ref_s = f"MV pair ({raw.get('n', 0)} lines)"
        elif vref is not None:
            ref_s = f"vocals LRC{vref:+d} (QA)"
        else:
            ref_s = "none (LRC is not truth)"
            raw, new, legacy_mae = {}, {}, None
        L.append(f"| {r['case']} | {kind} | {lrc_id} | {leg_s} | {'-' if last is None else '%+d' % last} | "
                 f"{res['conf']:.2f} | {lock_at or '-'} | {len(segs)}/{len(res['segments'])} | {ref_s} | "
                 f"{raw.get('mae', 'n/a')} | {legacy_mae if legacy_mae is not None else 'n/a'} | "
                 f"{new.get('mae', 'n/a')} | {new.get('p90', 'n/a')} |")
    L += ["", "Caveats:",
          "- Audio rows without a QA vocal-onset reference have no error columns. Compare `legacy` and "
          "`new@end` only for consistency across playbacks (~90 ms of playback-to-playback mapping noise).",
          "- MV references come from QA's audio-to-audio local windows anchored on the paired audio case's "
          "LRC (album timing); they inherit that LRC's own vocal-onset bias.",
          "- Quarantined v0 files (`features_v0_INVALID_gapbug`) are not used.", ""]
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
