"""B3 comparison table: new global aligner (backend.align, live-cadence replay of the captured features via
backend.align.evaluate.scan, read-only reuse) vs the legacy AutoSync offsets actually emitted live.

References ("required offset" = the offset that would put the shown LRC on the vocals, + = lyrics later):
  audio uploads : QA vocal-onset reference, median(phrase onset - shown line start) when MAD <= 200 ms, >= 5 lines
  music videos  : audio-to-audio truth: album LRC of the paired audio upload mapped into the MV by local
                  alignment windows, plus that upload's own vocal-onset bias (onset_a, MAD <= 200 ms):
                  required = -median(e_lrc) + onset_a over >= 5 verified lines. MV onset references are NOT used
                  (their ±1.5 s match window picks the wrong phrase when the MV offset is large).
Errors = |final shown offset - required| (legacy: emitted offset if locked else 0; engine: replay final
offset if provisional/locked else 0). False lock = locked/provisional with error > 300 ms.
Times are seconds of capture (media) from the start of the capture, for both engines.

  python -m tools.eval.b3_compare        -> .eval/results/b3_compare.md (+ .jsonl)
"""

from __future__ import annotations

import json
import sys

import numpy as np

from tools.eval.lrc import EVAL_DIR

RES = EVAL_DIR / "results"
FEAT = EVAL_DIR / "features"


def rows(p):
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip().startswith("{")]


def references():
    truth = {r["case"]: r for r in rows(RES / "b3_audio_truth.jsonl")}
    pairs = [p for p in rows(RES / "b3_pairs.jsonl") if not p.get("noise_floor")]
    ref = {}
    for c, t in truth.items():
        po = t.get("payload_onset") or {}
        if t["kind"] == "audio" and po.get("n", 0) >= 5 and po.get("mad_ms", 999) <= 200:
            ref[c] = {"required": po["median_ms"], "type": "onset", "n": po["n"], "mad": po["mad_ms"]}
    for p in pairs:
        if (p.get("n_lines") or 0) < 5 or not p.get("_e_lrc"):
            continue
        oa = (truth.get(p["a"]) or {}).get("payload_onset") or {}
        if oa.get("n", 0) < 5 or oa.get("mad_ms", 999) > 200:
            continue
        e = np.array(p["_e_lrc"], float)
        ref[p["b"]] = {"required": round(float(-np.median(e) + oa["median_ms"])), "type": "a2a+onset_a",
                       "n": int(e.size), "line_spread_ms": round(float(np.median(np.abs(e - np.median(e)))))}
    return ref


def replay(r):
    from backend.align.evaluate import build_template, load_lines, load_npz, lrc_duration_from_cache, scan
    live = RES / "live.jsonl"
    npz = FEAT / r["features"]
    feats = load_npz(npz)
    feats["vocal_db"] = np.where(feats["vocal_db"] <= -119.0, np.nan, feats["vocal_db"])
    lines, _ = load_lines(live, npz, r["case"])
    tpl = build_template(lines)
    md = ((r.get("gsmtc") or {}).get("duration_ms") or 0) / 1000 or None
    lrc_id = ((r.get("lyrics") or {}).get("match") or {}).get("lrclib_id")
    return scan(feats, tpl, md, ld=lrc_duration_from_cache(lrc_id))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ref = references()
    live = [r for r in rows(RES / "live.jsonl") if r.get("status") == "ok" and r.get("features")
            and (r.get("lyrics") or {}).get("status") in ("word_synced", "line_synced")]
    out = []
    for r in live:
        rec = {"case": r["case"], "kind": r["kind"], "ref": ref.get(r["case"])}
        leg = r.get("auto_final") or {}
        rec["legacy"] = int(leg.get("offset_ms", 0)) if leg.get("state") == "locked" else 0
        rec["legacy_locked"] = leg.get("state") == "locked"
        t0 = ((r.get("capture") or {}).get("t0_media_ms") or 0) / 1000
        fl = r.get("first_lock_media_ms")
        rec["legacy_lock_s"] = None if fl is None else round(fl / 1000 - t0, 1)
        try:
            sc = replay(r)
            rec["engine"] = sc["final"] if sc["final_state"] in ("locked", "provisional") else 0
            rec["engine_state"] = sc["final_state"]
            rec["engine_prov_s"], rec["engine_lock_s"] = sc["prov_s"], sc["lock_s"]
        except Exception as e:
            rec["engine_error"] = f"{type(e).__name__}: {e}"[:200]
        out.append(rec)
        print(f"{r['case'][:55]:55s} ref {rec['ref'] and rec['ref']['required']} legacy {rec['legacy']} "
              f"engine {rec.get('engine')} {rec.get('engine_state')}", flush=True)
    with open(RES / "b3_compare.jsonl", "w", encoding="utf-8") as f:
        for x in out:
            f.write(json.dumps(x) + "\n")
    write_md(out)


def write_md(out):
    L = ["# B3: new aligner (replay) vs legacy AutoSync (emitted live)", "",
         "All 71 ok cases were captured before the aligner was switched on (3a18e86); the legacy column is what "
         "the app emitted live, the engine column is backend.align's live-cadence replay (8 s steps) of the same "
         "captured features. See tools/eval/b3_compare.py for the reference definitions.", ""]
    L += ["| kind | n (with ref) | engine | lock+prov rate | false lock (>300 ms) | median abs err | within 100/200/300 ms | time-to-provisional / lock (capture s, median) |",
          "|---|---|---|---|---|---|---|---|"]
    for kind in ("audio", "mv"):
        xs = [x for x in out if x["kind"] == kind and x["ref"] and "engine" in x]
        if not xs:
            continue
        req = np.array([x["ref"]["required"] for x in xs], float)
        for name in ("legacy", "engine"):
            off = np.array([x[name] for x in xs], float)
            err = np.abs(off - req)
            if name == "legacy":
                active = np.array([x["legacy_locked"] for x in xs])
                tl = [x["legacy_lock_s"] for x in xs if x["legacy_lock_s"] is not None]
                times = f"- / {np.median(tl):.0f}" if tl else "-"
            else:
                active = np.array([x.get("engine_state") in ("locked", "provisional") for x in xs])
                tp = [x["engine_prov_s"] for x in xs if x.get("engine_prov_s") is not None]
                tl = [x["engine_lock_s"] for x in xs if x.get("engine_lock_s") is not None]
                times = f"{np.median(tp):.0f} / {np.median(tl):.0f}" if tp and tl else (
                    f"{np.median(tp):.0f} / -" if tp else "-")
            fl = int(np.sum(active & (err > 300)))
            L.append(f"| {kind} | {len(xs)} | {name} | {int(active.sum())}/{len(xs)} | {fl}/{int(active.sum())} | "
                     f"{np.median(err):.0f} | {np.mean(err <= 100):.0%}/{np.mean(err <= 200):.0%}/{np.mean(err <= 300):.0%} | {times} |")
    L += ["", "Worst engine errors (case, required, legacy, engine, state):", ""]
    xs = [x for x in out if x["ref"] and "engine" in x]
    for x in sorted(xs, key=lambda x: -abs(x["engine"] - x["ref"]["required"]))[:8]:
        L.append(f"- {x['case']}: required {x['ref']['required']:+d} ({x['ref']['type']}), legacy {x['legacy']:+d}, "
                 f"engine {x['engine']:+d} {x.get('engine_state')}")
    L += ["", f"Cases without a usable reference: {sum(1 for x in out if not x['ref'])}; engine replay errors: "
          f"{sum(1 for x in out if 'engine_error' in x)}", ""]
    (RES / "b3_compare.md").write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
