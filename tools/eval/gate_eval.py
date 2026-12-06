"""A9 intro-gate evaluation on the playlist recapture (passive rows recorded while playlist.py ran).

Reference singer start (media s):
  audio upload : first shown line start + its vocal-onset offset (phrase onset nearest the first line within
                 ±1.5 s; fallback: the case's phon_ref offset if available)
  MV           : the audio upload's singer start mapped into the MV by local audio-to-audio windows
                 (features.local_windows / ref_time, >= 2 agreeing windows)
Gate: gate_first_onset from the npz (vocal_gate's own code path, see features.gate_features).
"Lyrics before singer" = gate onset more than 300 ms before the reference singer start.
Also lists the passive pipeline's final sync.auto and the installed app's final align state per track
(app log read by the caller via PowerShell and passed as a JSON file of {wall_start, duration_ms, final}).

  python -m tools.eval.gate_eval [--app-log-json path]
"""

from __future__ import annotations

import argparse
import json
import sys
from difflib import SequenceMatcher

import numpy as np

from tools.eval.lrc import EVAL_DIR
from tools.eval.b3_audio_truth import nearest, phrase_onsets
from tools.eval.features import local_windows, ref_time

RES = EVAL_DIR / "results"
FEAT = EVAL_DIR / "features"


def load(name):
    d = np.load(FEAT / name)
    return {k: d[k] for k in d.files}


def venv_onset(f, t0):
    """Updated gate (vocal_gate.VocalEnvOnset, pack path) replayed on the stored Demucs vocal envelope,
    pushed in 0.5 s media-stamped chunks. None if the class is absent or no onset."""
    try:
        from backend.align.vocal_gate import VocalEnvOnset
    except Exception:
        return None
    g = VocalEnvOnset()
    v = np.asarray(f["vocal_env"], np.float64)
    for i in range(0, v.size, 50):
        on = g.push(v[i:i + 50], t0 + i / 100)
        if on is not None:
            return round(float(on), 2)
    return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-log-json")
    ap.add_argument("--since", default="2026-12-06T06:28")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    plan = json.loads((RES / "playlist_plan.json").read_text(encoding="utf-8"))
    rows = [json.loads(l) for l in (RES / "live.jsonl").read_text(encoding="utf-8").splitlines()]
    rows = [r for r in rows if r.get("passive") and r.get("started", "") >= a.since]
    app = json.loads(open(a.app_log_json, encoding="utf-8").read()) if a.app_log_json else []
    cases = {}
    used = set()
    for it in plan:
        sc = [(SequenceMatcher(None, (r["video"]["title"] or "").casefold(), it["title"].casefold()).ratio(), i)
              for i, r in enumerate(rows) if r.get("status") == "ok" and i not in used]
        sc = [x for x in sc if x[0] >= 0.85]
        if sc:
            best = max(sc)[1]
            used.add(best)
            cases[(it["song"]["artist"], it["song"]["title"], it["kind"])] = rows[best]
    out = []
    for (artist, title, kind), r in cases.items():
        f = load(r["features"])
        t0 = float(f["t0_media_ms"]) / 1000
        lines = [l for l in (r.get("lyrics") or {}).get("lines") or [] if l[0] is not None]
        rec = {"song": f"{artist} - {title}", "kind": kind, "case": r["case"], "t0": round(t0, 2),
               "gate_t0": round(float(f.get("gate_t0", np.nan)), 2),
               "lyrics": (r.get("lyrics") or {}).get("status"),
               "lrc_first_line_s": round(lines[0][0] / 1000, 2) if lines else None,
               "gate_first_onset": float(f.get("gate_first_onset", np.nan)),
               "gate_onsets": [round(x, 2) for x in np.asarray(f.get("gate_onsets", []))[:6]],
               "venv_onset": venv_onset(f, t0),
               "pipeline_final": r.get("auto_final"), "row": r}
        if kind == "audio" and lines:
            # primary reference: phonetic fit (independent of the envelope gates); fallback: phrase onset
            ph = None
            try:
                from tools.eval.phon_ref import case_ref
                cr = case_ref(r) or {}
                ph = cr.get("phon_ref")
            except Exception:
                ph = None
            on = phrase_onsets(f["vocal_env"], t0)
            d = nearest([lines[0][0] / 1000], on, -1.5, 1.5)
            rec["singer_onset_ref"] = round(lines[0][0] / 1000 + d[0], 2) if d else None
            if ph is not None:
                rec["singer_start"] = round(lines[0][0] / 1000 + ph / 1000, 2)
                rec["ref_type"] = "phon"
            else:
                rec["singer_start"] = rec["singer_onset_ref"]
                rec["ref_type"] = "onset" if d else None
        out.append(rec)
    by_song = {}
    for x in out:
        by_song.setdefault(x["song"], {})[x["kind"]] = x
    for s, d in by_song.items():
        if "audio" in d and "mv" in d and d["audio"].get("singer_start") is not None:
            fa, fb = load(d["audio"]["row"]["features"]), load(d["mv"]["row"]["features"])
            w = local_windows(fa, fb, float(fa["t0_media_ms"]), float(fb["t0_media_ms"]))
            rt = ref_time(d["audio"]["singer_start"] * 1000, w)
            d["mv"]["singer_start"] = None if rt is None else round(rt / 1000, 2)
            d["mv"]["ref_type"] = "a2a" if rt is not None else None
    # installed app per track: match by wall time (row started) and GSMTC duration
    for x in out:
        dur = (x["row"].get("gsmtc") or {}).get("duration_ms")
        cand = [t for t in app if dur and abs((t.get("duration_ms") or 0) - dur) <= 1500]
        x["app_final"] = cand[-1].get("final") if cand else None
    L = ["| song | kind | from (s) | LRC line 1 | singer (ref type) | mix gate | env gate | env - singer | pipeline final | app final |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    errs, errs_env = [], []
    early = late = early_env = late_env = 0
    for x in sorted(out, key=lambda x: (x["song"], x["kind"])):
        g, sgr = x["gate_first_onset"], x.get("singer_start")
        dlt = None if (sgr is None or not np.isfinite(g)) else round((g - sgr) * 1000)
        ve = x.get("venv_onset")
        dle = None if (sgr is None or ve is None) else round((ve - sgr) * 1000)
        if dlt is not None:
            errs.append(dlt)
            early += dlt < -300
            late += dlt > 1000
        if dle is not None:
            errs_env.append(dle)
            early_env += dle < -300
            late_env += dle > 1000
        pf = x["pipeline_final"] or {}
        L.append(f"| {x['song'][:30]} | {x['kind']} | {x['t0']} | {x['lrc_first_line_s']} | {sgr} ({x.get('ref_type')}) | "
                 f"{'none' if not np.isfinite(g) else round(g, 2)} | {ve} | {dle} | {pf.get('state')} {pf.get('offset_ms')} | "
                 f"{x['app_final']} |")
    ee = np.array(errs_env, float)
    if ee.size:
        L += ["", f"env gate (VocalEnvOnset replay): with reference {ee.size}; before singer > 300 ms: {early_env}; "
              f"> 1 s late: {late_env}; median |env - singer| {np.median(np.abs(ee)):.0f} ms; within 300 ms: "
              f"{np.mean(np.abs(ee) <= 300):.0%}; signed median {np.median(ee):+.0f} ms"]
    e = np.array(errs, float)
    L += ["", f"mix gate: cases {len(out)}, with reference {e.size}; gate before singer by > 300 ms (lyrics before singer): "
          f"{early}; gate > 1 s late: {late}; median |gate - singer| "
          f"{np.median(np.abs(e)) if e.size else float('nan'):.0f} ms; within 300 ms: "
          f"{np.mean(np.abs(e) <= 300) if e.size else float('nan'):.0%}"]
    for x in out:
        x.pop("row", None)
    (RES / "gate_eval.jsonl").write_text("\n".join(json.dumps(x) for x in out) + "\n", encoding="utf-8")
    (RES / "gate_eval.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
