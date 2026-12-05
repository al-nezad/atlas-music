"""B3 audio-referenced checks of LRCLIB timing itself (no second video needed).

For every ok live case with features and a matched LRCLIB record:
  * phrase onsets from the captured Demucs vocal envelope (backend.autosync.detect_onsets, 20 s windows,
    10 s hop -- the same detector AutoSync uses), in media time;
  * line starts of the record's lyricsfile AND of its syncedLyrics, each matched to the nearest phrase
    onset within [-1.5, +1.5] s -> per-source median / MAD of (onset - line start), match rate;
  * for word-synced records: word starts vs vocal spectral-flux peaks (onset_env) within ±250 ms ->
    median signed delta (positive = audio later than the LRCLIB word time).
Only lines/words inside the captured media range are used. The detector has its own bias (threshold
crossing + refinement); compare sources against each other, and treat absolute values as approximate.
Writes .eval/results/b3_audio_truth.jsonl and prints a summary.
"""

from __future__ import annotations

import json
import sys

import numpy as np

from tools.eval.lrc import EVAL_DIR, CachedClient
from backend.autosync import detect_onsets
from backend.lrclib import parse_record
from backend.parser import parse_lrc, parse_lyricsfile

RES = EVAL_DIR / "results"
FEAT = EVAL_DIR / "features"


def phrase_onsets(vocal_env, t0_s):
    v = np.asarray(vocal_env, dtype=float)
    on = []
    for s0 in range(0, max(1, len(v) - 1000), 1000):
        seg = v[s0: s0 + 2000]
        if seg.size >= 500:
            on += list(detect_onsets(seg) + t0_s + s0 / 100)
    on = np.array(sorted(on))
    if on.size:  # merge duplicates from overlapping windows
        keep = [on[0]]
        for x in on[1:]:
            if x - keep[-1] > 0.15:
                keep.append(x)
        on = np.array(keep)
    return on


def flux_peaks(onset_env, t0_s):
    o = np.asarray(onset_env, dtype=float)
    if o.size < 5:
        return np.zeros(0)
    med = np.median(o)
    mad = np.median(np.abs(o - med)) + 1e-9
    thr = med + 3 * mad
    pk = [i for i in range(1, o.size - 1) if o[i] >= thr and o[i] >= o[i - 1] and o[i] > o[i + 1]]
    return t0_s + np.array(pk) / 100.0


def train_lag(times_s, onset_env, t0_s, max_lag_ms=400, center_ms=0):
    """Lag (ms) maximising the correlation between a Gaussian impulse train at the given times and the
    vocal spectral-flux envelope; positive = audio later than the given times. Returns (lag, peak, runner)."""
    o = np.asarray(onset_env, float)
    o = (o - o.mean()) / (o.std() + 1e-9)
    n = o.size
    tr = np.zeros(n)
    k = np.exp(-0.5 * (np.arange(-6, 7) / 3.0) ** 2)  # sigma 30 ms
    for t in times_s:
        i = int(round((t - t0_s) * 100))
        if 6 <= i < n - 6:
            tr[i - 6: i + 7] += k
    tr = (tr - tr.mean()) / (tr.std() + 1e-9)
    lags = np.arange((center_ms - max_lag_ms) // 10, (center_ms + max_lag_ms) // 10 + 1)
    v = np.array([np.mean(tr[max(0, -L): n - max(0, L)] * o[max(0, L): n - max(0, -L)]) for L in lags])
    b = int(np.argmax(v))
    far = np.abs(lags - lags[b]) >= 8
    return int(lags[b] * 10), round(float(v[b]), 3), round(float(v[far].max()), 3)


def stats(deltas):
    d = np.asarray(deltas, float)
    if d.size == 0:
        return {"n": 0}
    med = float(np.median(d))
    return {"n": int(d.size), "median_ms": round(1000 * med), "mad_ms": round(1000 * float(np.median(np.abs(d - med)))),
            "mae_ms": round(1000 * float(np.mean(np.abs(d))))}


def nearest(starts_s, onsets, lo, hi):
    out = []
    for s in starts_s:
        c = onsets[(onsets >= s + lo) & (onsets <= s + hi)]
        if c.size:
            out.append(float(c[np.argmin(np.abs(c - s))] - s))
    return out


def find_record(cli, song, rid):
    from tools.eval.b1 import song_rows
    rows = song_rows(cli, song) or []
    for r in rows:
        if r.get("id") == rid:
            return parse_record(r)
    try:
        return parse_record(cli._request(f"/api/get/{rid}", {}))
    except Exception:
        return None


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    cli = CachedClient()
    rows = [json.loads(l) for l in (RES / "live.jsonl").read_text(encoding="utf-8").splitlines()]
    out = []
    for r in rows:
        if r.get("status") != "ok" or not r.get("features"):
            continue
        m = ((r.get("lyrics") or {}).get("match") or {}).get("lrclib_id")
        if not m:
            continue
        c = find_record(cli, r["song"], m)
        if c is None:
            continue
        d = np.load(FEAT / r["features"])
        t0 = float(d["t0_media_ms"]) / 1000
        dur = len(d["vocal_env"]) / 100
        on = phrase_onsets(d["vocal_env"], t0)
        pk = flux_peaks(d["onset_env"], t0)
        inside = lambda s: t0 + 2 <= s <= t0 + dur - 2
        rec = {"case": r["case"], "kind": r["kind"], "song": r["song"], "lrclib_id": m, "status": r["lyrics"]["status"],
               "auto_final": (r.get("auto_final") or {}).get("offset_ms"),
               "auto_state": (r.get("auto_final") or {}).get("state")}
        # reference vs the lines the app actually showed (payload line starts, numbers only in the row)
        pl = [x[0] / 1000 for x in (r["lyrics"].get("lines") or []) if x[0] is not None and inside(x[0] / 1000)]
        rec["payload_onset"] = dict(stats(nearest(pl, on, -1.5, 1.5)), lines=len(pl))
        if len(pl) >= 6:
            rec["payload_line_lag"] = train_lag(pl, d["onset_env"], t0, 1500)
        lf = lrc = None
        try:
            if c.lyricsfile:
                _, lf = parse_lyricsfile(c.lyricsfile, None)
        except Exception:
            lf = None
        try:
            if c.synced_lyrics:
                lrc = parse_lrc(c.synced_lyrics, None)
        except Exception:
            lrc = None
        if lf and lrc:
            from backend.timing import timing_agreement
            ag = timing_agreement(lrc, lf)
            rec["lf_minus_lrc_ms"] = None if ag is None else round(ag[1])
        for name, L in (("lf", lf), ("lrc", lrc)):
            if L:
                st = [l["start_ms"] / 1000 for l in L if inside(l["start_ms"] / 1000)]
                dl = nearest(st, on, -1.5, 1.5)
                rec[name] = dict(stats(dl), lines=len(st))
        if lf and any(l["words"] for l in lf):
            ws = [w["start_ms"] / 1000 for l in lf for w in l["words"][1:] if inside(w["start_ms"] / 1000)]
            if len(ws) >= 20:
                # word trains are near-periodic (~350 ms per word): an unconstrained search aliases, so the
                # search is centred on this case's line-level lag (sparse line-start train, ±800 ms)
                c0 = (rec.get("payload_line_lag") or [0])[0]
                rec["word_lag"] = train_lag(ws, d["onset_env"], t0, 150, c0)
                rec["word_lag_ctrl_plus150"] = train_lag([w + 0.15 for w in ws], d["onset_env"], t0, 300, c0)
                rec["word_lag_minus_line_lag"] = rec["word_lag"][0] - c0
        out.append(rec)
    with open(RES / "b3_audio_truth.jsonl", "w", encoding="utf-8") as f:
        for x in out:
            f.write(json.dumps(x) + "\n")
    # summary
    diff = [x for x in out if x.get("lf_minus_lrc_ms") is not None and abs(x["lf_minus_lrc_ms"]) > 300
            and x.get("lf", {}).get("n", 0) >= 4 and x.get("lrc", {}).get("n", 0) >= 4]
    same = [x for x in out if x.get("lf_minus_lrc_ms") is not None and abs(x["lf_minus_lrc_ms"]) <= 300]
    print(f"cases {len(out)}; lyricsfile vs own LRC differ > 300 ms: {len(diff)}; agree: {len(same)}")
    for x in diff:
        a, b = x["lf"], x["lrc"]
        win = "lyricsfile" if abs(a["median_ms"]) + a["mad_ms"] < abs(b["median_ms"]) + b["mad_ms"] else "syncedLyrics"
        print(f"  {x['song']['artist']} - {x['song']['title']} [{x['kind']}] #{x['lrclib_id']}: lf-lrc {x['lf_minus_lrc_ms']:+d} ms; "
              f"onset-lf median {a['median_ms']:+d} MAD {a['mad_ms']} ({a['n']}/{a['lines']}); "
              f"onset-lrc median {b['median_ms']:+d} MAD {b['mad_ms']} ({b['n']}/{b['lines']}) -> {win}")
    for name in ("lf", "lrc"):
        meds = [x[name]["median_ms"] for x in same if x.get(name, {}).get("n", 0) >= 4]
        if meds:
            print(f"agreeing records, onset - {name} line start: median of per-case medians {np.median(meds):+.0f} ms "
                  f"(P25 {np.percentile(meds, 25):+.0f}, P75 {np.percentile(meds, 75):+.0f}, n={len(meds)})")
    print("per-case reference vs shown lines (audio - shown; + = lyrics early):")
    for x in out:
        po = x.get("payload_onset", {})
        print(f"  {x['case'][:58]:58s} {x['status']:11s} onset-line median {po.get('median_ms', 'na'):>5} MAD "
              f"{po.get('mad_ms', 'na'):>4} ({po.get('n', 0)}/{po.get('lines', 0)}) line-train lag "
              f"{(x.get('payload_line_lag') or ['na'])[0]:>5} word lag {(x.get('word_lag') or ['na'])[0]:>5} "
              f"auto {x['auto_final']} {x['auto_state']}")
    wv = [x for x in out if x.get("word_lag")]
    if wv:
        print(f"word-synced cases {len(wv)}: word-train vs vocal-flux lag (audio - LRCLIB word time): "
              + ", ".join(f"{x['song']['title'][:18]} {x['word_lag'][0]:+d} ms (peak {x['word_lag'][1]}, ctrl+150 -> "
                          f"{x['word_lag_ctrl_plus150'][0]:+d})" for x in wv))
        print(f"  median word lag {np.median([x['word_lag'][0] for x in wv]):+.0f} ms; word lag minus line lag "
              f"median {np.median([x['word_lag_minus_line_lag'] for x in wv]):+.0f} ms over {len(wv)} cases")


if __name__ == "__main__":
    main()


def residual_summary(path=RES / "b3_audio_truth.jsonl") -> list[str]:
    """Shown-timing residual per case = measured (phrase onset - shown line) - auto offset applied at the end
    (0 unless locked). |residual| is how far the lyrics still were from the vocals after auto-sync."""
    xs = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
    out = []
    for kind in ("audio", "mv"):
        ks = [x for x in xs if x["kind"] == kind and x.get("payload_onset", {}).get("n", 0) >= 5
              and x["payload_onset"]["mad_ms"] <= 200]
        if not ks:
            continue
        raw = np.array([x["payload_onset"]["median_ms"] for x in ks], float)
        auto = np.array([(x["auto_final"] or 0) if x["auto_state"] == "locked" else 0 for x in ks], float)
        res = raw - auto
        locked = np.array([x["auto_state"] == "locked" for x in ks])
        out.append(f"{kind}: {len(ks)} cases with a clean vocal reference (>= 5 lines, MAD <= 200 ms); locked {locked.sum()}")
        out.append(f"  |vocal - shown| before auto-sync: median {np.median(np.abs(raw)):.0f} ms, P90 {np.percentile(np.abs(raw), 90):.0f}")
        out.append(f"  |vocal - shown| after auto-sync:  median {np.median(np.abs(res)):.0f} ms, P90 {np.percentile(np.abs(res), 90):.0f}; "
                   f"within 100/200/300 ms: {np.mean(np.abs(res) <= 100):.0%}/{np.mean(np.abs(res) <= 200):.0%}/{np.mean(np.abs(res) <= 300):.0%}")
        if locked.any():
            out.append(f"  locked cases residual: median {np.median(res[locked]):+.0f} ms (signed; + = lyrics still early), "
                       f"false locks |res| > 300 ms: {int(np.sum(np.abs(res[locked]) > 300))}/{int(locked.sum())}")
    return out


if __name__ == "__main__" and False:
    pass
