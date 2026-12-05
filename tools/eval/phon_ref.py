"""phon_ref: a timing reference independent of detect_onsets (lead request, 2026-12-05).

For every live case whose npz carries `phon_post` (wav2vec2 CTC letter posteriors of the Demucs vocals,
50 fps): score each candidate offset o (-10 .. +15 s, 20 ms steps) by how well the shown lines' expected
letter profiles (backend.align.phonetic.line_profiles, 3 parts per line) match the observed posteriors in
the sung span [start + o, start + o + min(0.85 * line duration, 8 s)] (cosine of letter distributions,
blank / separator excluded), averaged over lines inside the capture.
  z       = (peak - mean) / std over all offsets
  margin  = z(peak) - z(best offset >= 1 s away)
  split   = peak offset of the first and second half of the lines (consistency, <= 150 ms)
phon_ref = peak offset if z >= 3.3, margin >= 0.8 and the halves agree; otherwise None (no reference).
Cross-play consistency (same song played again) is reported in the summary.
Lyric text is read from the LRCLIB cache in memory only (never stored or printed); lines are matched to the
case's stored line hashes.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict

import numpy as np

from tools.eval.lrc import EVAL_DIR, CachedClient
from tools.eval.live import thash

RES = EVAL_DIR / "results"
FEAT = EVAL_DIR / "features"
LAGS = np.arange(-10.0, 15.0001, 0.02)
Z_MIN, MARGIN_MIN, SPLIT_TOL_MS = 3.3, 0.8, 150


def shown_texts(row):
    """Texts of the shown lines (in memory), matched by stored hash; None where unknown."""
    from tools.eval.b3_audio_truth import find_record
    from backend.parser import build_lyrics
    m = ((row.get("lyrics") or {}).get("match") or {}).get("lrclib_id")
    c = find_record(CachedClient(offline=True), row["song"], m) if m else None
    if c is None:
        return None
    dur = (row.get("gsmtc") or {}).get("duration_ms")
    try:
        _, lines = build_lyrics(c, dur, True)
    except Exception:
        return None
    by_hash = defaultdict(list)
    for l in lines:
        by_hash[thash(l["text"])].append(l)
    out = []
    for st, en, h, _ in row["lyrics"]["lines"]:
        cand = [l for l in by_hash.get(h, []) if l["start_ms"] == st]
        out.append(cand[0]["text"] if cand else None)
    return out


def fit(post, t0_s, fps, lines, lags=LAGS):
    """lines: [(start_s, end_s, profile (3 x 29))] -> score per lag."""
    from backend.align.phonetic import BLANK, SEP
    P = np.asarray(post, np.float32).copy()
    P[:, BLANK] = 0
    P[:, SEP] = 0
    # cumulative sums for fast span means
    C = np.vstack([np.zeros((1, P.shape[1]), np.float32), np.cumsum(P, axis=0)])
    n = P.shape[0]
    scores = np.full(lags.size, np.nan)
    for k, o in enumerate(lags):
        vals = []
        for s, e, prof in lines:
            span = min(0.85 * max(e - s, 0.3), 8.0)
            a = s + o
            for part in range(3):
                i0 = int(round((a + span * part / 3 - t0_s) * fps))
                i1 = int(round((a + span * (part + 1) / 3 - t0_s) * fps))
                if i0 < 0 or i1 > n or i1 - i0 < 3:
                    continue
                obs = C[i1] - C[i0]
                no = np.linalg.norm(obs)
                ne = np.linalg.norm(prof[part])
                if no > 1e-6 and ne > 0:
                    vals.append(float(obs @ prof[part] / (no * ne)))
        if len(vals) >= 15:
            scores[k] = float(np.mean(vals))
    return scores


def peak_stats(scores, lags=LAGS):
    ok = np.isfinite(scores)
    if ok.sum() < 50:
        return None
    s = np.where(ok, scores, np.nanmin(scores))
    mu, sd = float(np.mean(s[ok])), float(np.std(s[ok])) + 1e-9
    z = (s - mu) / sd
    k = int(np.argmax(z))
    far = np.abs(lags - lags[k]) >= 1.0
    return {"offset_ms": int(round(lags[k] * 1000)), "z": round(float(z[k]), 2),
            "margin": round(float(z[k] - z[far].max()), 2) if far.any() else None}


def case_ref(row):
    d = np.load(FEAT / row["features"])
    if "phon_post" not in d.files:
        return None
    texts = shown_texts(row)
    if texts is None:
        return {"error": "no record text"}
    from backend.align.phonetic import line_profiles
    t0 = float(d["t0_media_ms"]) / 1000
    fps = float(d["phon_fps"])
    dur = d["phon_post"].shape[0] / fps
    lines = []
    for (st, en, h, _), tx in zip(row["lyrics"]["lines"], texts):
        if st is None or not tx:
            continue
        s, e = st / 1000, en / 1000
        if t0 - 10 <= s <= t0 + dur:  # candidates may move it into the capture
            prof = line_profiles(tx, 3)
            if prof.sum() > 0:
                lines.append((s, e, prof))
    if len(lines) < 8:
        return {"error": f"only {len(lines)} lines"}
    post = d["phon_post"]
    full = peak_stats(fit(post, t0, fps, lines))
    half = len(lines) // 2
    h1 = peak_stats(fit(post, t0, fps, lines[:half]))
    h2 = peak_stats(fit(post, t0, fps, lines[half:]))
    out = {"full": full, "half1": h1, "half2": h2, "n_lines": len(lines)}
    agree = h1 is not None and h2 is not None and abs(h1["offset_ms"] - h2["offset_ms"]) <= SPLIT_TOL_MS
    ok = full is not None and full["z"] >= Z_MIN and (full["margin"] or 0) >= MARGIN_MIN and agree
    out["phon_ref"] = full["offset_ms"] if ok else None
    return out


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    rows = [json.loads(l) for l in (RES / "live.jsonl").read_text(encoding="utf-8").splitlines()]
    rows = [r for r in rows if r.get("status") == "ok" and r.get("features")
            and (r.get("lyrics") or {}).get("status") in ("word_synced", "line_synced")]
    cmp_ = {}
    if (RES / "b3_compare.jsonl").exists():
        cmp_ = {json.loads(l)["case"]: json.loads(l) for l in (RES / "b3_compare.jsonl").read_text().splitlines()}
    out = []
    for r in rows:
        try:
            ref = case_ref(r)
        except Exception as e:
            ref = {"error": f"{type(e).__name__}: {e}"[:200]}
        if ref is None:
            continue
        c = cmp_.get(r["case"], {})
        rec = {"case": r["case"], "song": r["song"], "lrclib_id": r["lyrics"]["match"]["lrclib_id"],
               "git_head": r.get("git_head"), "align_mode": r.get("align_mode"), **ref,
               "live": c.get("legacy"), "legacy_replay": c.get("legacy_replay"), "engine_replay": c.get("engine"),
               "engine_replay_state": c.get("engine_state")}
        out.append(rec)
        f = ref.get("full") or {}
        print(f"{r['case'][:52]:52s} phon peak {f.get('offset_ms')} z {f.get('z')} margin {f.get('margin')} "
              f"halves {(ref.get('half1') or {}).get('offset_ms')}/{(ref.get('half2') or {}).get('offset_ms')} "
              f"-> phon_ref {ref.get('phon_ref')} | live {rec['live']} legacy_replay {rec['legacy_replay']} "
              f"engine_replay {rec['engine_replay']} {ref.get('error', '')}", flush=True)
    with open(RES / "phon_ref.jsonl", "w", encoding="utf-8") as fh:
        for x in out:
            fh.write(json.dumps(x) + "\n")
    # cross-play consistency: same LRCLIB record played more than once
    by = defaultdict(list)
    for x in out:
        if x.get("phon_ref") is not None:
            by[x["lrclib_id"]].append(x["phon_ref"])
    multi = {k: v for k, v in by.items() if len(v) > 1}
    print("cross-play phon_ref spread (ms):", {k: max(v) - min(v) for k, v in multi.items()})
    ok = [x for x in out if x.get("phon_ref") is not None]
    for name in ("live", "legacy_replay", "engine_replay"):
        e = [abs((x[name] or 0) - x["phon_ref"]) for x in ok if x.get(name) is not None]
        if e:
            e = np.array(e, float)
            print(f"{name:14s} vs phon_ref: n={e.size} median |err| {np.median(e):.0f} ms, "
                  f"within 100/200/300: {np.mean(e <= 100):.0%}/{np.mean(e <= 200):.0%}/{np.mean(e <= 300):.0%}")


if __name__ == "__main__":
    main()
