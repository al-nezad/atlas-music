"""B3 scoring: pairs (audio upload ≈ album timing, official MV) from .eval/results/live.jsonl.

Δ = audio-to-audio alignment of the captured features (media_b = media_a + Δ). Reference for the MV's
line i = a_start_i + Δ (album LRC + Δ). Lines of a and b are paired by normalized-text hash (monotonic LCS),
so the MV may have chosen a different LRC record.
  err_final_i   = (b_start_i + auto_b_final) - (a_start_i + Δ)      what the user sees after auto-sync
  err_lrc_i     = b_start_i - (a_start_i + Δ)                       chosen LRC alone (no auto-sync)
  err_rel_i     = (b_start_i + auto_b) - (a_start_i + auto_a + Δ)   consistency incl. auto-sync on (a)
Writes .eval/results/b3_pairs.jsonl and live_summary.md.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict

import numpy as np

from tools.eval.lrc import EVAL_DIR
from tools.eval.metrics import summarize

RES = EVAL_DIR / "results"
FEAT = EVAL_DIR / "features"
DELTA_MIN_PEAK = 0.35
DELTA_MAX_WIN_MAD_MS = 60.0
FALSE_LOCK_MS = 300


def load_rows():
    p = RES / "live.jsonl"
    rows = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    return rows


def lcs_pairs(ha: list[str], hb: list[str], ta=None, tb=None, delta_ms: float = 0.0,
              penalty_per_s: float = 1.0 / 60) -> list[tuple[int, int]]:
    """Monotonic pairing of equal-hash lines maximising matches; with times given, each match scores
    1 - |tb - (ta + delta)| * penalty_per_s (s), so repeated chorus lines pair with the temporally
    consistent instance while errors of many seconds still pair when the structure demands it."""
    n, m = len(ha), len(hb)
    dp = np.zeros((n + 1, m + 1))
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            best = max(dp[i + 1, j], dp[i, j + 1])
            if ha[i] == hb[j]:
                w = 1.0
                if ta is not None:
                    w -= min(0.9, abs(tb[j] - (ta[i] + delta_ms)) / 1000.0 * penalty_per_s)
                best = max(best, dp[i + 1, j + 1] + w)
            dp[i, j] = best
    i = j = 0
    out = []
    while i < n and j < m:
        if ha[i] == hb[j]:
            w = 1.0
            if ta is not None:
                w -= min(0.9, abs(tb[j] - (ta[i] + delta_ms)) / 1000.0 * penalty_per_s)
            if abs(dp[i, j] - (dp[i + 1, j + 1] + w)) < 1e-9:
                out.append((i, j))
                i += 1
                j += 1
                continue
        if dp[i + 1, j] >= dp[i, j + 1]:
            i += 1
        else:
            j += 1
    return out


def offset_at(syncs: list[dict], media_ms: float) -> int:
    """Auto offset in effect (what the app applied) when the media was at media_ms (0 before any lock)."""
    off = 0
    for s in syncs:
        if s.get("media_ms") is not None and s["media_ms"] <= media_ms:
            off = int(s["offset_ms"])  # the app applies the emitted offset (0 while measuring)
    return off


def final_offset(row) -> int:
    f = row.get("auto_final") or {}
    return int(f.get("offset_ms", 0)) if f.get("state") == "locked" else 0


def load_feat(name):
    d = np.load(FEAT / name)
    return {k: d[k] for k in d.files}, float(d["t0_media_ms"])


def score_pair(a: dict, b: dict) -> dict:
    from tools.eval.features import align, local_windows, ref_time
    fa, ta = load_feat(a["features"])
    fb, tb = load_feat(b["features"])
    al = align(fa, fb, ta, tb)
    wins = local_windows(fa, fb, ta, tb)
    out = {"song": a["song"], "a": a["case"], "b": b["case"], "align": {k: v for k, v in al.items() if k != "windows"},
           "a_status": (a.get("lyrics") or {}).get("status"), "b_status": (b.get("lyrics") or {}).get("status"),
           "a_match": ((a.get("lyrics") or {}).get("match") or {}).get("lrclib_id"),
           "b_match": ((b.get("lyrics") or {}).get("match") or {}).get("lrclib_id"),
           "a_len": a["video"]["length_s"], "b_len": b["video"]["length_s"],
           "b_gsmtc_dur": (b.get("gsmtc") or {}).get("duration_ms"),
           "a_auto": a.get("auto_final"), "b_auto": b.get("auto_final"),
           "b_lock_media_ms": b.get("first_lock_media_ms"), "a_lock_media_ms": a.get("first_lock_media_ms"),
           "b_coarse": b.get("autosync_coarse")}
    good = al["fine_peak"] >= DELTA_MIN_PEAK and (al["win_mad_ms"] is not None and al["win_mad_ms"] <= DELTA_MAX_WIN_MAD_MS) \
        and al["coarse_peak"] > al["coarse_runner"]
    out["delta_ok"] = bool(good)  # global Δ diagnostic only; per-line reference uses local windows
    la, lb = (a.get("lyrics") or {}).get("lines") or [], (b.get("lyrics") or {}).get("lines") or []
    timed = lambda L: [l for l in L if l[0] is not None]
    la, lb = timed(la), timed(lb)
    if not la or not lb:
        out["note"] = "no timed lyrics on one side"
        return out
    d = al["delta_s"] * 1000
    pairs = lcs_pairs([l[2] for l in la], [l[2] for l in lb], [l[0] for l in la], [l[0] for l in lb], d)
    auto_a, auto_b = final_offset(a), final_offset(b)
    capb = b.get("capture") or {}
    b_end_media = (capb.get("t0_media_ms") or 0) + 1000 * (capb.get("seconds") or 0)
    e_final, e_lrc, e_rel, e_live = [], [], [], []
    unverified = 0
    for i, j in pairs:
        ref = ref_time(la[i][0], wins)  # piecewise (handles MV edits); None outside verified audio
        if ref is None:
            unverified += 1
            continue
        e_lrc.append(lb[j][0] - ref)
        e_final.append(lb[j][0] + auto_b - ref)
        e_rel.append(lb[j][0] + auto_b - (ref + auto_a))
        if lb[j][0] <= b_end_media:  # line was actually played during the capture: offset in effect then
            e_live.append(lb[j][0] + offset_at(b.get("sync") or [], lb[j][0]) - ref)
    out["n_lines"] = len(pairs) - unverified
    out["n_unverified"] = unverified
    out["local_windows"] = wins
    if not e_lrc:
        out["note"] = "no verifiable lines"
        return out
    out["truth_offset_b_ms"] = round(float(-np.median(e_lrc)), 1)  # offset that would zero the error
    out["err_lrc"] = summarize(e_lrc)
    out["err_final"] = summarize(e_final)
    out["err_rel"] = summarize(e_rel)
    out["err_live_played"] = summarize(e_live)
    out["_e_final"] = [round(x) for x in e_final]
    out["_e_lrc"] = [round(x) for x in e_lrc]
    if (b.get("auto_final") or {}).get("state") == "locked":
        out["false_lock"] = bool(abs(np.median(e_final)) > FALSE_LOCK_MS)
    return out


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    rows = load_rows()
    by_song = defaultdict(dict)
    for r in rows:
        if r.get("status") == "ok" and r.get("features"):
            k = json.dumps(r["song"], sort_keys=True)
            key = r["kind"] + ("_rep" if r["case"].endswith("__r1") else "")
            by_song[k][key] = r
    results = []
    for k, d in by_song.items():
        if "audio" in d and "mv" in d:
            try:
                results.append(score_pair(d["audio"], d["mv"]))
            except Exception as e:
                results.append({"song": json.loads(k), "error": f"{type(e).__name__}: {e}"})
        if "audio" in d and "audio_rep" in d:
            try:
                from tools.eval.features import local_windows
                fa, ta = load_feat(d["audio"]["features"])
                fb, tb = load_feat(d["audio_rep"]["features"])
                ws = [w for w in local_windows(fa, fb, ta, tb) if w["peak"] >= 0.5]
                ds = [w["delta_s"] for w in ws]
                results.append({"song": json.loads(k), "noise_floor": True, "n_windows": len(ds),
                                "align": {"delta_s": round(float(np.median(ds)), 4) if ds else None,
                                          "spread_ms": round(1000 * (max(ds) - min(ds)), 1) if ds else None}})
            except Exception as e:
                results.append({"song": json.loads(k), "noise_floor": True, "error": str(e)})
    with open(RES / "b3_pairs.jsonl", "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")
    write_summary(rows, results)


def write_summary(rows, results):
    st = defaultdict(int)
    for r in rows:
        st[r.get("status")] += 1
    cases = [r for r in rows if r.get("status") == "ok"]
    lyr = defaultdict(int)
    for r in cases:
        lyr[f"{r['kind']}:{(r.get('lyrics') or {}).get('status')}"] += 1
    locks = defaultdict(lambda: [0, 0])
    ttl = defaultdict(list)
    for r in cases:
        timed = (r.get("lyrics") or {}).get("status") in ("word_synced", "line_synced")
        if not timed:
            continue
        locks[r["kind"]][1] += 1
        if r.get("first_lock_media_ms") is not None:
            locks[r["kind"]][0] += 1
            t_l = (r.get("lyrics") or {}).get("t_media_ms") or 0
            ttl[r["kind"]].append((r["first_lock_media_ms"] - t_l) / 1000)
    pairs = [p for p in results if not p.get("noise_floor") and "err_final" in p]
    okp = [p for p in pairs if p.get("n_lines", 0) >= 3]
    L = ["# B3 live summary", "", f"cases by status: {dict(st)}", f"ok cases lyrics status: {dict(lyr)}", ""]
    for k, (n, m) in locks.items():
        t = ttl[k]
        L.append(f"- {k}: lock rate {n}/{m}" + (f", time-to-lock median {np.median(t):.1f} s (media, from lyrics load)" if t else ""))
    L += ["", f"pairs scored: {len(pairs)} (>= 3 lines with verified local reference: {len(okp)}; "
          f"verified lines {sum(p.get('n_lines', 0) for p in pairs)}, unverifiable {sum(p.get('n_unverified', 0) for p in pairs)})", ""]

    def pool(key, ps):
        e = []
        w = []
        for p in ps:
            xs = p.get("_e_" + key, [])
            e += xs
            w += [1 / len(xs)] * len(xs) if xs else []
        return summarize(e, w) if e else {"n": 0}

    if okp:
        L.append("Per-line error vs reference (album LRC mapped by local audio alignment), song-weighted:")
        L.append(f"- chosen LRC only (no auto-sync): {pool('lrc', okp)}")
        L.append(f"- with final auto offset:         {pool('final', okp)}")
        fl = [p for p in okp if "false_lock" in p]
        L.append(f"- false locks (> {FALSE_LOCK_MS} ms off): {sum(p['false_lock'] for p in fl)}/{len(fl)} locked MV cases")
        same = sum(1 for p in okp if p["a_match"] == p["b_match"])
        L.append(f"- MV chose same LRCLIB record as audio: {same}/{len(okp)}")
        L += ["", "Worst MV cases (|median err_final|):"]
        for p in sorted(okp, key=lambda p: -abs(p["err_final"].get("bias", 0)))[:8]:
            lw = [w["delta_s"] for w in p.get("local_windows", []) if w["peak"] >= 0.5]
            L.append(f"- {p['song']['artist']} - {p['song']['title']}: local Δ "
                     f"{(min(lw) if lw else float('nan')):+.2f}..{(max(lw) if lw else float('nan')):+.2f} s, "
                     f"lrc bias {p['err_lrc'].get('bias')} ms, final bias {p['err_final'].get('bias')} ms, "
                     f"auto_b={(p.get('b_auto') or {}).get('offset_ms')} {(p.get('b_auto') or {}).get('state')}, "
                     f"status a/b {p['a_status']}/{p['b_status']}, match {p['a_match']}/{p['b_match']}")
    bad = [p for p in pairs if not p.get("delta_ok")]
    if bad:
        L += ["", f"Δ rejected ({len(bad)}): " + "; ".join(
            f"{p['song']['title']} peak={p['align']['fine_peak']} winMAD={p['align']['win_mad_ms']}" for p in bad[:10])]
    nf = [p for p in results if p.get("noise_floor")]
    if nf:
        L += ["", "Noise floor (same audio video twice, Δ should be 0): " + "; ".join(
            f"{p['song']['title']}: Δ={p.get('align', {}).get('delta_s')} s (window spread "
            f"{p.get('align', {}).get('spread_ms')} ms, {p.get('n_windows')} windows)" for p in nf)]
    (RES / "live_summary.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main(sys.argv[1:])
