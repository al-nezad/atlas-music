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


class _StoredEnv:
    """Separator stand-in for the legacy replay: returns the stored Demucs vocal envelope (dB @100 fps)."""

    def __init__(self, env, t0_s):
        self.env, self.t0 = np.asarray(env, float), t0_s
        self.mode = "cuda"
        self.last_ms = 0.0
        self.peak_mib = 0.0
        self.cur = 0

    def load(self):
        return "cuda"

    def envelope(self, x, sr):
        n = x.shape[-1]
        return self.env[self.cur: self.cur + n], "cuda"


def legacy_replay(r):
    """Legacy AutoSync (aligner off) replayed on the stored vocal envelope at its live cadence: 20 s windows
    every 8 s from the first lyrics-ready moment. Returns (final_state, final_offset, first_lock_capture_s)."""
    import os
    os.environ["ATLASMUSIC_ALIGN"] = "off"
    from backend.autosync import AutoSync
    d = np.load(FEAT / r["features"])
    env = d["vocal_env"].astype(float)
    t0 = float(d["t0_media_ms"]) / 1000
    lines = [l for l in (r.get("lyrics") or {}).get("lines") or [] if l[0] is not None]
    starts = [int(l[0]) for l in lines]
    ends = [int(l[1]) for l in lines]
    sep = _StoredEnv(env, t0)
    a = AutoSync(lambda n, p: None, lambda: None, separator=sep, capture=False)
    a._tid = "replay"  # fresh per-track state from __init__ (no cached offset, no wide search)
    t_ly = ((r.get("lyrics") or {}).get("t_media_ms") or t0 * 1000) / 1000
    first_lock, state, off = None, "measuring", 0
    t = max(t0 + 10.0, t_ly + 8.0)
    while t <= t0 + env.size / 100:
        w0 = max(t0, t - 20.0)
        i0, i1 = int(round((w0 - t0) * 100)), int(round((t - t0) * 100))
        sep.cur = i0
        out = a.process_window(np.zeros((1, i1 - i0), np.float32), 100, w0, starts, ends)
        if a._last_emit:
            state, off = a._last_emit["state"], a._last_emit["offset_ms"]
            if state == "locked" and first_lock is None:
                first_lock = round(t - t0, 1)
        t += 8.0
    return state, off if state == "locked" else 0, first_lock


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
        rec["legacy"] = int(leg.get("offset_ms", 0)) if leg.get("state") in ("locked", "provisional") else 0
        rec["live_provisional"] = leg.get("state") == "provisional"
        rec["legacy_locked"] = leg.get("state") == "locked"
        t0 = ((r.get("capture") or {}).get("t0_media_ms") or 0) / 1000
        fl = r.get("first_lock_media_ms")
        rec["legacy_lock_s"] = None if fl is None else round(fl / 1000 - t0, 1)
        rec["align_mode_live"] = r.get("align_mode")
        try:
            st, off, fl = legacy_replay(r)
            rec["legacy_replay"], rec["legacy_replay_state"], rec["legacy_replay_lock_s"] = off, st, fl
        except Exception as e:
            rec["legacy_replay_error"] = f"{type(e).__name__}: {e}"[:200]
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
    L = ["# B3: legacy AutoSync vs new aligner", "",
         "Rows: `legacy live` = offset the app emitted live (cases captured before 3a18e86, align_mode != on); "
         "`legacy replay` = legacy estimator (aligner off, current backend code) replayed on the stored vocal "
         "envelope at its live cadence; `engine replay` = backend.align live-cadence replay (8 s steps) of the "
         "stored features; `engine live` = offset emitted live with align_mode=on (passive `__user` cases). "
         "Replays share the reference's feature timeline; live rows use AutoSync's own capture. "
         "See tools/eval/b3_compare.py for the reference definitions.", "",
         "| kind | engine | n (with ref) | lock(+prov) rate | false lock (>300 ms) | median abs err | within 100/200/300 ms | time-to-prov / lock (capture s, median) |",
         "|---|---|---|---|---|---|---|---|"]

    def row(kind, name, xs, off_key, active_fn, prov_key=None, lock_key=None):
        if not xs:
            return
        req = np.array([x["ref"]["required"] for x in xs], float)
        off = np.array([x.get(off_key) or 0 for x in xs], float)
        err = np.abs(off - req)
        active = np.array([active_fn(x) for x in xs])
        tp = [x[prov_key] for x in xs if prov_key and x.get(prov_key) is not None]
        tl = [x[lock_key] for x in xs if lock_key and x.get(lock_key) is not None]
        times = f"{np.median(tp):.0f}" if tp else "-"
        times += f" / {np.median(tl):.0f}" if tl else " / -"
        fl = int(np.sum(active & (err > 300)))
        L.append(f"| {kind} | {name} | {len(xs)} | {int(active.sum())}/{len(xs)} | {fl}/{int(active.sum())} | "
                 f"{np.median(err):.0f} | {np.mean(err <= 100):.0%}/{np.mean(err <= 200):.0%}/{np.mean(err <= 300):.0%} | {times} |")

    for kind in ("audio", "mv"):
        pre = [x for x in out if x["kind"] == kind and x["ref"] and x.get("align_mode_live") != "on"]
        on = [x for x in out if x["kind"] == kind and x["ref"] and x.get("align_mode_live") == "on"]
        row(kind, "legacy live", pre, "legacy", lambda x: x["legacy_locked"], None, "legacy_lock_s")
        row(kind, "legacy replay", [x for x in pre if "legacy_replay" in x], "legacy_replay",
            lambda x: x.get("legacy_replay_state") == "locked", None, "legacy_replay_lock_s")
        row(kind, "engine replay", [x for x in pre if "engine" in x], "engine",
            lambda x: x.get("engine_state") in ("locked", "provisional"), "engine_prov_s", "engine_lock_s")
        row(kind, "engine live (user)", on, "legacy", lambda x: x["legacy_locked"] or x.get("live_provisional"),
            None, "legacy_lock_s")
    L += ["", "Worst engine-replay errors (case, required, legacy live, legacy replay, engine replay):", ""]
    xs = [x for x in out if x["ref"] and "engine" in x]
    for x in sorted(xs, key=lambda x: -abs(x["engine"] - x["ref"]["required"]))[:8]:
        L.append(f"- {x['case']}: required {x['ref']['required']:+d} ({x['ref']['type']}), legacy {x['legacy']:+d}, "
                 f"legacy replay {x.get('legacy_replay')}, engine {x['engine']:+d} {x.get('engine_state')}")
    L += ["", f"Cases without a usable reference: {sum(1 for x in out if not x['ref'])}; engine replay errors: "
          f"{sum(1 for x in out if 'engine_error' in x)}; legacy replay errors: "
          f"{sum(1 for x in out if 'legacy_replay_error' in x)}", ""]
    (RES / "b3_compare.md").write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
