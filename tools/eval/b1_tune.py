"""B1 tuning on the DEV split only; held-out is evaluated once for the chosen configs.

  python -m tools.eval.b1_tune grid      # constants grid (shipped function) + alternative function grid
  python -m tools.eval.b1_tune stats     # truth structure on dev (ms/syllable, span fraction)

Objective: song-weighted MAE of non-first words, mean of the two input variants (lrc-like ends, lf ends).
"""

from __future__ import annotations

import itertools
import json
import sys

import numpy as np

from tools.eval.b1 import CASES, errors, report, run_node
from tools.eval.lrc import EVAL_DIR
from tools.eval.metrics import summarize, word_tokens

OUT = EVAL_DIR / "results" / "b1_tune.jsonl"

# Alternative estimator (appended to estimate.js source under test; uses its syllables()).
# Differences vs shipped: the reveal span is driven by the syllables *before* the last word (the last word's
# own length does not push it later), a per-line rate cap, and an optional proportional cap on the line.
ALT_FN = r"""
export function estimateWordTimesAlt(line) {
  const text = String(line?.text ?? '').replace(/\s+/g, ' ').trim();
  const start = line?.start_ms;
  if (!text || typeof start !== 'number' || !Number.isFinite(start)) return [];
  const words = text.split(' ').filter(Boolean).map((t) => t.slice(0, MAX_WORD_CHARS));
  const n = words.length;
  const end = typeof line.end_ms === 'number' && Number.isFinite(line.end_ms) && line.end_ms > start ? line.end_ms : null;
  const syl = words.map(syllables);
  const weight = words.map((t, i) => syl[i] + (/[,.?!;:]$/.test(t) ? PAUSE_WEIGHT : 0));
  const before = weight.slice(0, n - 1).reduce((a, b) => a + b, 0);
  const lineDur = end != null ? end - start : (before + 1) * ALT_MS_PER_SYL / ALT_SPAN;
  // span of the last word's birth: syllables-before x rate, capped by a fraction of the line
  const span = Math.min(ALT_SPAN * lineDur, before * ALT_MS_PER_SYL);
  const minGap = Math.min(MIN_GAP_MS, lineDur / Math.max(1, n));
  const births = new Array(n);
  let cum = 0;
  for (let i = 0; i < n; i++) {
    births[i] = i === 0 ? start : Math.max(start + (before ? span * cum / before : 0), births[i - 1] + minGap);
    cum += weight[i];
  }
  return words.map((t, i) => ({ text: t, start_ms: Math.round(births[i]), end_ms: Math.round(i + 1 < n ? births[i + 1] : (end ?? births[i] + 400)) }));
}
"""


# Whole-song estimator: singing rate (ms per syllable) estimated per song from all its lines, then each line
# reveals its words at that rate, capped to a fraction of the line. Needs every line of the song (the
# renderer has the full lyrics payload).
SONG_FN = r"""
export function estimateSongWordTimes(lines) {
  const prep = lines.map((line) => {
    const text = String(line?.text ?? '').replace(/\s+/g, ' ').trim();
    const words = text ? text.split(' ').filter(Boolean).map((t) => t.slice(0, MAX_WORD_CHARS)) : [];
    const syl = words.map(syllables);
    const weight = words.map((t, i) => syl[i] + (/[,.?!;:]$/.test(t) ? PAUSE_WEIGHT : 0));
    const end = typeof line.end_ms === 'number' && line.end_ms > line.start_ms ? line.end_ms : null;
    return { line, words, syl, weight, end };
  });
  const rates = [];
  for (const p of prep) {
    const tot = p.syl.reduce((a, b) => a + b, 0);
    if (p.words.length >= 3 && p.end != null) rates.push((p.end - p.line.start_ms) / tot);
  }
  rates.sort((a, b) => a - b);
  let rate = rates.length ? rates[Math.floor(rates.length * SONG_RATE_Q)] * SONG_RATE_K : 300;
  rate = Math.max(SONG_RATE_MIN, Math.min(SONG_RATE_MAX, rate));
  return prep.map((p) => {
    const n = p.words.length, start = p.line.start_ms;
    if (!n || typeof start !== 'number') return [];
    const before = p.weight.slice(0, n - 1).reduce((a, b) => a + b, 0);
    const dur = p.end != null ? p.end - start : (before + 1) * rate / SONG_SPAN;
    const span = Math.min(SONG_SPAN * dur, before * rate);
    const minGap = Math.min(MIN_GAP_MS, dur / Math.max(1, n));
    const births = new Array(n);
    let cum = 0;
    for (let i = 0; i < n; i++) {
      births[i] = i === 0 ? start : Math.max(start + (before ? span * cum / before : 0), births[i - 1] + minGap);
      cum += p.weight[i];
    }
    return p.words.map((t, i) => ({ text: t, start_ms: Math.round(births[i]) }));
  });
}
"""


def song_cfg(k, q, span, pw, gap, lo=120, hi=700):
    return {"__body__": f"const SONG_RATE_K = {k}; const SONG_RATE_Q = {q}; const SONG_SPAN = {span}; "
                        f"const SONG_RATE_MIN = {lo}; const SONG_RATE_MAX = {hi};\n" + SONG_FN,
            "__songfn__": "estimateSongWordTimes", "PAUSE_WEIGHT": pw, "MIN_GAP_MS": gap,
            "_song": {"SONG_RATE_K": k, "SONG_RATE_Q": q, "SONG_SPAN": span, "SONG_RATE_MIN": lo, "SONG_RATE_MAX": hi}}


def dev_cases(cases):
    return [c for c in cases if c["split"] == "dev"]


def objective(cases, preds, variant):
    r = errors(cases, preds, variant)
    s = summarize(r["err_nf"], r["w_nf"])
    return s


def run_grid(cases, configs, chunk=40):
    res = []
    for i in range(0, len(configs), chunk):
        cc = configs[i:i + chunk]
        pl = run_node(cases, "lrc", cc)
        pf = run_node(cases, "lf", cc)
        for cfg, a, b in zip(cc, pl, pf):
            sa, sb = objective(cases, a, "lrc"), objective(cases, b, "lf")
            res.append({"cfg": cfg, "lrc": sa, "lf": sb, "obj": (sa["mae"] + sb["mae"]) / 2})
        print(f"  {i + len(cc)}/{len(configs)} best so far {min(r['obj'] for r in res):.1f}", flush=True)
    return res


def cmd_grid():
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    dev = dev_cases(cases)
    configs = []
    for msps, span, pw, gap in itertools.product([180, 220, 260, 300, 350, 450, 600], [0.5, 0.65, 0.8, 0.95],
                                                 [0.0, 0.6, 1.2], [60, 120]):
        configs.append({"MS_PER_SYLLABLE": msps, "SPAN_OF_LINE": span, "PAUSE_WEIGHT": pw, "MIN_GAP_MS": gap})
    for msps, span, pw, gap in itertools.product([160, 190, 220, 250, 280, 320], [0.5, 0.65, 0.8, 0.95],
                                                 [0.0, 0.6, 1.2], [60, 120]):
        configs.append({"__body__": f"const ALT_MS_PER_SYL = {msps}; const ALT_SPAN = {span};\n" + ALT_FN,
                        "__fn__": "estimateWordTimesAlt", "PAUSE_WEIGHT": pw, "MIN_GAP_MS": gap,
                        "_alt": {"ALT_MS_PER_SYL": msps, "ALT_SPAN": span}})
    for k, q, span, pw, gap in itertools.product([0.5, 0.6, 0.7, 0.8, 0.9, 1.0], [0.25, 0.5], [0.65, 0.8, 0.95],
                                                 [0.0, 0.6, 1.2], [60, 120]):
        configs.append(song_cfg(k, q, span, pw, gap))
    res = run_grid(dev, configs)
    res.sort(key=lambda r: r["obj"])
    with open(OUT, "w", encoding="utf-8") as f:
        for r in res:
            f.write(json.dumps(r) + "\n")
    base = run_grid(dev, [{}])[0]
    print("shipped (dev):", base["obj"], base["lrc"], base["lf"])
    best_ship = next(r for r in res if "__fn__" not in r["cfg"] and "__songfn__" not in r["cfg"])
    best_alt = next(r for r in res if "__fn__" in r["cfg"])
    best_song = next(r for r in res if "__songfn__" in r["cfg"])
    for name, r in (("best constants", best_ship), ("best alt fn", best_alt), ("best song fn", best_song)):
        cfg = {k: v for k, v in r["cfg"].items() if k != "__body__"}
        print(name, "(dev):", r["obj"], cfg, r["lrc"], r["lf"])
    # held-out: evaluated once for shipped, best constants, best alt
    held = [c for c in cases if c["split"] == "held"]
    out = {}
    for name, cfg in (("shipped", {}), ("best_constants", best_ship["cfg"]), ("best_alt", best_alt["cfg"]),
                      ("best_song", best_song["cfg"])):
        for v in ("lrc", "lf"):
            p = run_node(held, v, [cfg])[0]
            r = errors(held, p, v)
            out[f"{name}/{v}"] = {"excl_first": summarize(r["err_nf"], r["w_nf"]), "all": summarize(r["err"], r["w"])}
    (EVAL_DIR / "results" / "b1_heldout.json").write_text(json.dumps(
        {"best_constants": {k: v for k, v in best_ship["cfg"].items()},
         "best_alt": {k: v for k, v in best_alt["cfg"].items() if k != "__body__"},
         "best_song": {k: v for k, v in best_song["cfg"].items() if k != "__body__"}, "held": out}, indent=1))
    for k, v in out.items():
        print("HELD", k, v)


def cmd_stats():
    cases = dev_cases(json.loads(CASES.read_text(encoding="utf-8")))
    import subprocess  # noqa
    from tools.eval.b1 import HERE  # noqa
    msps, frac_nx, frac_lf = [], [], []
    for c in cases:
        for l in c["lines"]:
            t = l["truth"]
            if len(t) < 3:
                continue
            span = t[-1] - t[0]
            dur_nx, dur_lf = l["nx_end"] - l["lf_start"], l["lf_end"] - l["lf_start"]
            if dur_nx > 0:
                frac_nx.append(span / dur_nx)
            if dur_lf > 0:
                frac_lf.append(span / dur_lf)
            msps.append(span / (len(t) - 1))
    q = lambda a: [round(float(np.percentile(a, p)), 2) for p in (10, 25, 50, 75, 90)]
    print("ms per word gap (P10..P90):", q(msps))
    print("last-word-birth / line dur, next-start ends:", q(frac_nx))
    print("last-word-birth / line dur, lyricsfile ends:", q(frac_lf))


if __name__ == "__main__":
    {"grid": cmd_grid, "stats": cmd_stats}[sys.argv[1]]()
