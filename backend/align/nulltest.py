"""Wrong-song false-lock rate on real captured features.

    python -m backend.align.nulltest [--per-file 70] [--workers 8] [--seed 1] [--step 8]

Each trial pairs one real feature file (.eval/features/*.npz that has a live.jsonl row) with the LRC of a
random OTHER song from the QA LRCLIB cache (.eval/lrclib_cache/**.json.gz, syncedLyrics records). The
capture is replayed at the live cadence (prefix grows by --step seconds up to the whole file). A trial is a
false lock if the engine reports a locked (or provisional) segment at any prefix. Prints rates with 95 %
Wilson intervals.
"""

from __future__ import annotations

import argparse
import gzip
import json
import random
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
EVAL = ROOT / ".eval"


def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def load_lrcs(cache: Path) -> list[dict]:
    from .template import parse_lrc
    seen, out = set(), []
    for p in cache.rglob("*.json.gz"):
        try:
            d = json.loads(gzip.open(p).read())
        except Exception:
            continue
        stack = [d]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                if isinstance(o.get("syncedLyrics"), str) and o.get("id") not in seen:
                    seen.add(o.get("id"))
                    lines = parse_lrc(o["syncedLyrics"])
                    if len(lines) >= 8:
                        try:
                            dur = float(o.get("duration")) if o.get("duration") else None
                        except (TypeError, ValueError):
                            dur = None
                        out.append({"id": o.get("id"), "artist": o.get("artistName") or "",
                                    "title": o.get("trackName") or "", "lines": lines, "duration": dur})
                stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(o)
    return out


class _StoredSep:
    mode, last_ms, peak_mib = "cuda", 0.0, 0.0

    def __init__(self, env):
        self.env, self.cur = env, 0

    def load(self):
        return "cuda"

    def envelope(self, x, sr):
        return self.env[self.cur: self.cur + x.shape[-1]], "cuda"


class _LegacySim:
    """The legacy phrase-onset estimator on the same stored envelope and the same (wrong) lyrics, at the live
    cadence (20 s windows): its locked offset at each step, or None."""

    def __init__(self, f, lines):
        import os
        os.environ["ATLASMUSIC_ALIGN"] = "off"
        from ..autosync import AutoSync
        env = np.nan_to_num(np.asarray(f["vocal_db"], float), nan=-90.0)
        self.t0 = f["t0"]
        self.sep = _StoredSep(env)
        self.a = AutoSync(lambda n, p: None, lambda: None, separator=self.sep, capture=False)
        self.a._tid = "null"
        tl = [l for l in lines if l.get("start_ms") is not None]
        self.starts = [int(l["start_ms"]) for l in tl]
        self.ends = [int(l.get("end_ms") or l["start_ms"] + 3000) for l in tl]
        self.n = env.size

    def step(self, t):
        w0 = max(self.t0, t - 20.0)
        i0, i1 = int(round((w0 - self.t0) * 100)), min(self.n, int(round((t - self.t0) * 100)))
        if i1 - i0 < 1000:
            return None
        self.sep.cur = i0
        self.a.process_window(np.zeros((1, i1 - i0), np.float32), 100, w0, self.starts, self.ends)
        e = self.a._last_emit
        return e["offset_ms"] if e and e["state"] == "locked" else None


def _steps_record(r, t) -> dict:
    segs = [sg for sg in r.segments if sg.n_obs >= 2]
    if not segs:
        return {"t": t}
    sg = max(segs, key=lambda x: (x.n_obs, x.conf))
    return {"t": t, "off": round(sg.offset_at(t - sg.a), 3), "n_obs": sg.n_obs, "z": round(sg.z, 2),
            "conf": round(sg.conf, 3), "margin": round(sg.margin, 3), "llr": round(sg.llr, 2), "inf": sg.n_inf,
            "units": sg.n_units, "sprt": sg.sprt, "state": sg.locked_by, "a0": round(sg.a - sg.b * sg.tm, 3)}


def _trial(args) -> dict:
    npz, lines, md, step, lid = args[:5]
    record = args[5] if len(args) > 5 else False
    ld = args[6] if len(args) > 6 else None
    from .engine import align
    from .features import load_npz
    from .template import build_template
    f = load_npz(npz)
    db = np.where(f["vocal_db"] <= -119, np.nan, f["vocal_db"])
    tpl = build_template(lines)
    prov = lock = False
    detail = None
    steps = []
    fallback = False  # legacy lock + engine agreement (the 'on'-mode combined path)
    legacy = _LegacySim(f, lines)
    for p in range(int(step) * 2, int(db.size / 100) + int(step), int(step)):
        n = min(db.size, p * 100)
        g = dict(f, vocal_db=np.concatenate([db[:n], np.full(db.size - n, np.nan)]))
        r = align(g, template=tpl, media_duration_s=md, lrc_duration_s=ld)
        t = f["t0"] + n / 100
        if record:
            steps.append(_steps_record(r, t))
        leg = legacy.step(t)
        if leg is not None and r.segment_at_media(t, provisional=True) is None:
            segs = [x for x in r.segments if x.n_obs >= 3 and x.sprt != "rejected"]
            if segs:
                b = max(segs, key=lambda x: x.n_obs)
                if abs(b.offset_at(t - b.a) * 1000 - leg) <= 250:
                    fallback = True
        sl = r.segment_at_media(t)
        sp = r.segment_at_media(t, provisional=True)
        if (sl or sp) and detail is None:
            detail = {"capture_s": p, "seg": (sl or sp).as_dict(), "sprt": r.summary().get("sprt")}
        lock |= sl is not None
        prov |= sp is not None
        if lock and not record:
            break
    return {"npz": Path(npz).name, "lrc": lid, "lock": lock, "prov": prov or lock, "detail": detail,
            "steps": steps, "fallback": fallback, "any": prov or lock or fallback}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-file", type=int, default=70)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--step", type=float, default=8.0)
    ap.add_argument("--match", default="", help="only feature files whose case contains this text")
    ap.add_argument("--record", help="write every step of every trial (null + own-song) to this jsonl")
    a = ap.parse_args(argv)
    rows = [json.loads(l) for l in (EVAL / "results" / "live.jsonl").read_text(encoding="utf-8").splitlines()
            if l.strip().startswith("{")]
    feats = [(r, EVAL / "features" / r["features"]) for r in rows
             if r.get("features") and (EVAL / "features" / r["features"]).exists() and a.match in r.get("case", "")]
    lrcs = load_lrcs(EVAL / "lrclib_cache")
    rng = random.Random(a.seed)
    jobs = []
    for r, npz in feats:
        song = (_norm(r["song"]["artist"]), _norm(r["song"]["title"]))
        pool = [x for x in lrcs if _norm(x["title"]) != song[1] and song[1] not in _norm(x["title"])]
        md = ((r.get("gsmtc") or {}).get("duration_ms") or 0) / 1000 or None
        for x in rng.sample(pool, min(a.per_file, len(pool))):
            jobs.append((str(npz), x["lines"], md, a.step, x["id"], bool(a.record), x.get("duration")))
        if a.record:  # the song's own lyrics: positives for threshold calibration
            from .evaluate import load_lines
            own, _ = load_lines(EVAL / "results" / "live.jsonl", npz, r["case"])
            from .evaluate import lrc_duration_from_cache
            lid_own = ((r.get("lyrics") or {}).get("match") or {}).get("lrclib_id")
            jobs.append((str(npz), own, md, a.step, "OWN:" + r["case"], True, lrc_duration_from_cache(lid_own)))
    print(f"{len(feats)} feature files, {len(lrcs)} LRCs in cache, {len(jobs)} trials", flush=True)
    with ProcessPoolExecutor(a.workers) as ex:
        res = list(ex.map(_trial, jobs, chunksize=4))
    if a.record:
        with open(a.record, "w", encoding="utf-8") as fh:
            for r in res:
                fh.write(json.dumps({k: r[k] for k in ("npz", "lrc", "steps")}) + "\n")
    res = [r for r in res if not str(r["lrc"]).startswith("OWN:")]
    n = len(res)
    for key in ("lock", "prov", "fallback", "any"):
        k = sum(r[key] for r in res)
        lo, hi = wilson(k, n)
        print(f"wrong-song {key}: {k}/{n} = {100 * k / max(n, 1):.2f} % (95 % CI {100 * lo:.2f}-{100 * hi:.2f} %)")
    per = {}
    for r in res:
        per.setdefault(r["npz"], [0, 0, 0])
        per[r["npz"]][0] += 1
        per[r["npz"]][1] += r["lock"]
        per[r["npz"]][2] += r["prov"]
    for k, v in per.items():
        print(f"  {k}: trials {v[0]} lock {v[1]} prov {v[2]}")
    for r in res:
        if r["prov"]:
            print("  FALSE", "lock" if r["lock"] else "prov", r["npz"], "lrc", r["lrc"], json.dumps(r["detail"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
