"""Global alignment of the LRC line sequence to vocal evidence.

Model: every line i gets an offset d_i (t_media = t_lyric + d_i) on a 50 ms grid, or is *deleted* (not in
this media, e.g. a verse cut from a music video). A Viterbi pass over lines maximises

    sum_i E_i(d_i)  -  drift cost (small |d_i - d_{i-1}|: tempo drift / LRC jitter)
                    -  jump cost (large change: an edit)  -  deletion costs

subject to monotonicity (mapped line starts never go backwards). E_i(d) is the line's local evidence:
vocal activity inside the line's confident sung span vs. inside its confident pre-line gap, plus the
phrase-onset strength at the mapped line start. Frames that were never captured carry no evidence (E = 0),
so progressive (partial) audio, trimmed intros and seeks are the same code path.

The backtracked path is split into segments (constant offset or a fitted rate), each segment gets a
calibrated confidence from (a) its peak vs. the best alternative offset >= 1 s away (line-period / chorus
aliasing) and (b) a null distribution from decoy templates (same line count, random line timing) scored
against the same audio. A segment locks only if both are clearly beaten. Finally every observed line is
refined within +-300 ms on the phrase-onset curve.

Sign: offset = t_media - t_lyric; positive = vocals later = lyrics must be shown later (= sync.auto offset).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import numpy as np

from .features import Prepared, prepare
from .template import Template, build_template


@dataclass
class Params:
    grid_s: float = 0.05
    lag_lo_s: float = -20.0         # default search range (extended by the duration gap); MVs can start 16 s in
    lag_hi_s: float = 45.0           # long MV intros (lead: cover at least -10 s .. +45 s)
    max_abs_lag_s: float = 150.0
    max_intro_s: float = 90.0
    w_act: float = 1.0
    w_on: float = 0.8
    act_clip: float = 2.0
    drift_steps: int = 1            # |delta d| <= 50 ms between consecutive lines (LRC jitter only)
    c_drift: float = 0.15           # per 50 ms step
    rates: tuple = (1.0, 0.99, 1.01, 0.98, 1.02, 0.97, 1.03, 0.96, 1.04, 0.95, 1.05)
    rate_pen: float = 1.5           # per 1 % rate change
    p_jump: float = 3.0
    p_del_enter: float = 2.0
    p_del_line: float = 0.15
    min_gap_s: float = 0.1
    min_rate: float = 0.6           # mapped line spacing >= 60 % of the LRC spacing (no pile-ups)
    min_cover: float = 0.5
    prior_per_s: float = 0.004
    seg_split_s: float = 0.3
    n_decoys: int = 24
    lock_conf: float = 0.6
    z_center: float = 3.0
    margin_full: float = 0.2
    n_full: float = 6.0
    local_s: float = 0.0            # near-prior lock window (0 = off)
    local_min_obs: int = 4
    local_alias_s: float = 0.5
    local_z_center: float = 3.5
    local_margin_full: float = 0.15
    anchor_conf: float = 0.9
    anchor_obs: int = 10
    anchor_seg_obs: int = 6         # an edited segment needs this many captured lines ...
    anchor_min_z: float = 2.0       # ... and must beat the song-level null at least weakly
    min_obs: int = 4
    refine_s: float = 0.3
    refine_min_peak: float = 0.25
    alias_s: float = 1.0
    use_flux: bool = False
    onset_db: bool = False
    gap_max_s: float = 1.5
    decision: str = "both"          # both (SPRT + decoy) | decoy: what locks a segment
    unit_gap_s: float = 0.5         # lines closer than this form one phrase unit (not independent evidence)
    sprt_mu1: float = 2.0           # expected cross-validated z of an aligned unit
    sprt_alpha: float = 0.01        # tolerated false-lock rate (lock threshold ln((1-beta)/alpha))
    sprt_alpha_prov: float = 0.05   # ... for the provisional state
    sprt_beta: float = 0.1          # tolerated missed-lock rate (reject threshold ln(beta/(1-alpha)))
    sprt_clip: float = 3.0          # one unit can move the LLR at most this much
    inf_z: float = 2.0
    lock_inf: int = 3               # informative units needed to lock (not all adjacent)
    prov_inf: int = 2
    prov_z: float = 1.5             # decoy z needed for the provisional state
    prov_obs: int = 3
    prov_band_s: float = 3.0
    prior_center_s: float | None = None  # A9 Gaussian offset prior (set by the live runner)
    prior_sigma_s: float = 8.0
    prior_weight: float = 0.5
    strong_z: float = 7.5
    strong_margin: float = 0.5
    strong_obs: int = 15
    refine_legacy: bool = True     # final fine offset from phrase onsets (legacy measurement)
    refine_lo_s: float = 0.5
    refine_hi_s: float = 0.8
    cusum: bool = False             # residual change-point split for edited videos (off until validated)
    cusum_win_s: float = 30.0
    cusum_gain: float = 6.0
    cusum_min_obs: int = 4
    cusum_max: int = 3
    prior_w: float = 0.6            # offset prior: w * N(expected, prior_sd) + (1 - w) * uniform
    prior_sd: float = 1.0
    balanced: bool = True
    w_sung: float = 0.7             # sung-on-silence must cost more than gap-on-silence earns
    w_phon: float = 3.0             # weight of the phonetic (CTC letter posterior) evidence (user cases: 3 best)
    w_word: float = 0.0             # weight of the word-onset train (word_synced lyrics)
    onset_pool: int = 12            # frames; onset max-pool (LRC line starts jitter ~200 ms)


@dataclass
class Segment:
    first: int                      # line indexes (inclusive)
    last: int
    lyr_t0: float                   # lyric time span (s)
    lyr_t1: float
    a: float                        # offset at lyric time tm: d(t) = a + b (t - tm)
    b: float
    tm: float
    n_lines: int
    n_obs: int
    conf: float = 0.0
    peak: float = 0.0
    runner: float = 0.0
    z: float = 0.0
    margin: float = 0.0
    prom: float = 0.0               # peak prominence over its own lag profile (robust z)
    refined: int = 0
    local: bool = False             # locked by the near-prior test
    provisional: bool = False       # locked by run-to-run agreement (engine.provisional)
    llr: float = 0.0                # SPRT log-likelihood ratio over independent phrase units
    n_units: int = 0
    n_inf: int = 0                  # informative units (cross-validated z >= INF_Z)
    sprt: str = "measuring"         # measuring | provisional | locked | rejected
    z_local: float = 0.0

    def offset_at(self, t_lyr: float) -> float:
        return self.a + self.b * (t_lyr - self.tm)

    @property
    def media_t0(self) -> float:
        return self.lyr_t0 + self.offset_at(self.lyr_t0)

    @property
    def media_t1(self) -> float:
        return self.lyr_t1 + self.offset_at(self.lyr_t1)

    locked_by: str = "measuring"     # final decision: locked | provisional | measuring
    priors: tuple = (0.0,)

    @property
    def locked(self) -> bool:
        return self.locked_by == "locked"

    @property
    def usable(self) -> bool:
        return self.locked_by in ("locked", "provisional")

    def as_dict(self) -> dict:
        return {"lines": [self.first, self.last], "lyr": [round(self.lyr_t0, 2), round(self.lyr_t1, 2)],
                "offset_ms": int(round(self.offset_at(self.lyr_t0) * 1000)), "rate": round(1.0 + self.b, 4),
                "conf": round(self.conf, 3), "n_obs": self.n_obs, "z": round(self.z, 2),
                "margin": round(self.margin, 3), "prom": round(self.prom, 1), "peak": round(self.peak, 3), "refined": self.refined, "local": self.local, "prov": self.provisional,
                "llr": round(self.llr, 2), "units": self.n_units, "inf": self.n_inf, "sprt": self.sprt}


@dataclass
class AlignResult:
    ok: bool
    reason: str
    segments: list = field(default_factory=list)
    line_offset: np.ndarray = None     # per line offset (s) from the segment fit; NaN for deleted lines
    line_refined: np.ndarray = None    # per line onset-refined offset (s); NaN if not refined
    line_deleted: np.ndarray = None
    line_obs: np.ndarray = None
    line_conf: np.ndarray = None
    covered_s: float = 0.0
    elapsed_ms: float = 0.0
    has_vocals: bool = False
    rate: float = 1.0
    provisional: bool = False
    sprt: dict = None

    @property
    def conf(self) -> float:
        return max((s.conf for s in self.segments), default=0.0)

    def segment_at_media(self, t_media: float, locked_only: bool = True, provisional: bool = False):
        """Segment whose mapped span contains t_media; between segments the earlier one (until the next
        segment's first line is near); before the first one, the first one. Only locked segments (plus
        provisional ones if asked) unless locked_only is False."""
        segs = [s for s in self.segments
                if not locked_only or s.locked or (provisional and s.locked_by == "provisional")]
        if not segs:
            return None
        best = segs[0]
        for s in segs:
            if s.media_t0 - 1.0 <= t_media:
                best = s
        return best

    def offset_ms_at_media(self, t_media: float) -> int | None:
        s = self.segment_at_media(t_media)
        if s is None:
            return None
        # invert t_media = t + d(t) approximately (rate ~ 1)
        t_lyr = t_media - s.offset_at(t_media - s.a)
        return int(round(s.offset_at(t_lyr) * 1000))

    def summary(self) -> dict:
        return {"ok": self.ok, "reason": self.reason, "conf": round(self.conf, 3),
                "covered_s": round(self.covered_s, 1), "rate": self.rate,
                "sprt": None if not self.sprt else {k: (round(v, 2) if isinstance(v, float) else v)
                                                     for k, v in self.sprt.items()}, "ms": round(self.elapsed_ms),
                "segments": [s.as_dict() for s in self.segments],
                "deleted": int(np.sum(self.line_deleted)) if self.line_deleted is not None else 0}


# ====================================================================== emissions

class _Evidence:
    def __init__(self, prep: Prepared, P: Params):
        self.prep = prep
        self.P = P
        self.N = prep.cov.size
        sd = float(np.std(prep.act[prep.cov])) if prep.cov.any() else 1.0
        a = np.clip(prep.act_c / max(sd, 0.15), -P.act_clip, P.act_clip)
        self.CA = np.concatenate([[0.0], np.cumsum(a)])
        self.CC = np.concatenate([[0.0], np.cumsum(prep.cov.astype(np.float64))])
        on = prep.onset
        # max-pool +-3 frames so a 50 ms grid never steps over an onset peak
        k = P.onset_pool
        padded = np.pad(on, k)
        self.Rs = np.max(np.stack([padded[j:j + on.size] for j in range(2 * k + 1)]), axis=0) if on.size else on
        self.R = on
        self.W = None  # word-onset train evidence (vocal flux, pooled +-50 ms, minus its mean)
        if prep.flux is not None and P.w_word > 0:
            kw = 5
            fp = np.pad(prep.flux, kw)
            pooled = np.max(np.stack([fp[j:j + prep.flux.size] for j in range(2 * kw + 1)]), axis=0)
            self.W = np.where(prep.cov, pooled - float(pooled[prep.cov].mean()), 0.0)

    def _idx(self, t: np.ndarray) -> np.ndarray:
        return np.clip(np.rint((t - self.prep.t0) * self.prep.fps).astype(np.int64), 0, self.N)

    PARTS = 3

    def phon_setup(self, tpl: Template) -> None:
        """Per real line and line part: cumulative per-frame log-likelihood ratio of the CTC letter
        posteriors under the part's expected letters vs the song-wide letter distribution."""
        self.PC = None
        prep, P = self.prep, self.P
        if prep.phon is None or P.w_phon <= 0 or not tpl.texts or not any(tpl.texts):
            return
        from .phonetic import BLANK, SEP, line_profiles
        post = prep.phon
        known = np.isfinite(post).all(axis=1)
        pk = np.where(known[:, None], post, 0.0)
        nb = np.clip(1.0 - pk[:, BLANK] - pk[:, SEP], 0.0, 1.0)
        let = pk[:, 2:] / np.maximum(nb, 1e-6)[:, None]
        w = nb * known
        if w.sum() < 5.0:
            return
        g = (let * w[:, None]).sum(axis=0) / w.sum() + 1e-4
        prof = np.stack([line_profiles(t, self.PARTS)[:, 2:] for t in tpl.texts])  # n x parts x 27
        has = prof.sum(axis=2) > 0                                                    # n x parts
        cols = prof.reshape(-1, prof.shape[2]).T                                      # 27 x (n*parts)
        num = let @ cols + 1e-3
        den = (let @ g)[:, None] + 1e-3
        llr = w[:, None] * np.log(num / den)                                          # T x (n*parts)
        self.PC = np.concatenate([np.zeros((1, llr.shape[1])), np.cumsum(llr, axis=0)])
        self.PK = np.concatenate([[0.0], np.cumsum(known.astype(np.float64))])
        self.p_has = has
        self.p_n = len(tpl.texts)

    def phon_term(self, src: np.ndarray, starts: np.ndarray, sung_end: np.ndarray, off: np.ndarray) -> np.ndarray:
        """Mean per-frame phonetic LLR over the line's sung span (3 parts in order), lines x lags."""
        out = np.zeros(off.shape)
        if getattr(self, "PC", None) is None:
            return out
        prep = self.prep
        T = self.PC.shape[0] - 1
        L = np.maximum(sung_end - starts, 0.3)
        tot = np.zeros(off.shape)
        cnt = np.zeros(off.shape)
        for k in range(self.PARTS):
            a = (starts + k * L / self.PARTS)[:, None] + off
            b = (starts + (k + 1) * L / self.PARTS)[:, None] + off
            ia = np.clip(np.rint((a - prep.phon_t0) * prep.phon_fps).astype(np.int64), 0, T)
            ib = np.clip(np.rint((b - prep.phon_t0) * prep.phon_fps).astype(np.int64), 0, T)
            col = (src * self.PARTS + k)
            s = self.PC[ib, col[:, None]] - self.PC[ia, col[:, None]]
            n = self.PK[ib] - self.PK[ia]
            ok = self.p_has[src, k][:, None] & (n > 2)
            tot += np.where(ok, s / np.maximum(n, 1.0), 0.0)
            cnt += ok
        return np.where(cnt > 0, tot / np.maximum(cnt, 1), 0.0)

    def words(self, word_lists: list, off: np.ndarray) -> np.ndarray:
        """Mean word-onset evidence per line (words after the first; lines without words -> 0)."""
        out = np.zeros(off.shape)
        if self.W is None:
            return out
        for r, ws in enumerate(word_lists):
            if ws is None or len(ws) < 2:
                continue
            w = np.asarray(ws[1:], dtype=np.float64)[:, None] + off[r][None, :]
            io = np.rint((w - self.prep.t0) * self.prep.fps).astype(np.int64)
            ok = (io >= 0) & (io < self.N)
            out[r] = np.where(ok, self.W[np.clip(io, 0, self.N - 1)], 0.0).mean(axis=0)
        return out

    def lines(self, s, conf_end, gap_lo, gap_hi, gap_before, off: np.ndarray, word_lists=None, phon=None):
        """E (n x M), cover (n x M) for lines with offsets `off` (n x M, seconds)."""
        P, fps = self.P, self.prep.fps
        s = s[:, None]
        ia, ib = self._idx(s + 0.05 + off), self._idx(conf_end[:, None] + off)
        sum_p = self.CA[ib] - self.CA[ia]
        cnt_p = self.CC[ib] - self.CC[ia]
        full_p = np.maximum(1.0, np.rint((conf_end - s[:, 0] - 0.05) * fps))[:, None]
        # the gap window is only the last GAP_MAX_S before the line: a long intro / break must not drown
        # the line's own evidence (it would score the same for any shift that keeps it silent)
        gap_lo = np.maximum(gap_lo, gap_hi - P.gap_max_s)
        has_gap = ((gap_hi - gap_lo) >= 0.3)[:, None]
        ga, gb = self._idx(gap_lo[:, None] + off), self._idx(gap_hi[:, None] + off)
        sum_n = np.where(has_gap, self.CA[gb] - self.CA[ga], 0.0)
        cnt_n = np.where(has_gap, self.CC[gb] - self.CC[ga], 0.0)
        full_n = np.where(has_gap, np.maximum(1.0, np.rint((gap_hi - gap_lo) * fps))[:, None], 0.0)
        tot = full_p + full_n
        if P.balanced:  # sung part and gap part weigh the same, whatever their lengths
            e_act = np.where(has_gap, P.w_sung * sum_p / full_p - (1.0 - P.w_sung) * sum_n / np.maximum(full_n, 1.0),
                             sum_p / full_p)
        else:
            e_act = (sum_p - sum_n) / tot
        cover = (cnt_p + cnt_n) / tot
        io = np.rint((s + off - self.prep.t0) * fps).astype(np.int64)
        ok = (io >= 0) & (io < self.N)
        r = np.where(ok, self.Rs[np.clip(io, 0, max(0, self.N - 1))], 0.0) if self.N else np.zeros_like(off)
        g = np.clip(gap_before / 0.6, 0.3, 1.0)[:, None]
        E = P.w_act * e_act + P.w_on * g * r
        if word_lists is not None and self.W is not None:
            E = E + P.w_word * self.words(word_lists, off)
        if phon is not None and getattr(self, "PC", None) is not None:
            E = E + P.w_phon * self.phon_term(phon[0], s[:, 0], phon[1], off)
        obs = cover >= P.min_cover
        return np.where(obs, E, 0.0), cover

    def template(self, tpl: Template, off: np.ndarray, rows=None):
        if rows is None:
            rows = np.arange(tpl.n)
        wl = None
        if tpl.has_words and tpl.word_starts:
            wl = [tpl.word_starts[i] for i in rows]
        ph = None
        if getattr(self, "PC", None) is not None:
            src = tpl.src[rows] if tpl.src is not None else np.asarray(rows)
            if src.size and int(np.max(src)) < self.p_n:
                ph = (src, tpl.sung_end[rows])
        return self.lines(tpl.starts[rows], tpl.conf_end[rows], tpl.gap_lo[rows], tpl.gap_hi[rows],
                          tpl.gap_before[rows], off, wl, ph)


# ====================================================================== DP

def _prefix_max(v: np.ndarray):
    pm = np.maximum.accumulate(v)
    # argmax of the prefix: index where the running max was set
    idx = np.arange(v.size)
    setter = np.where(v >= pm, idx, 0)
    return pm, np.maximum.accumulate(setter)


def _shift_down(v: np.ndarray, sg: int):
    """new[k] = v[k + sg]; indices below 0 are clamped into new[0] (max-merge). Returns (new, src)."""
    D = v.size
    new = np.full(D, -np.inf)
    src = np.zeros(D, dtype=np.int64)
    if sg <= 0:
        sg = 0
    if sg < D:
        new[: D - sg] = v[sg:]
        src[: D - sg] = np.arange(sg, D)
        j = int(np.argmax(v[: sg + 1]))
        new[0], src[0] = v[j], j
    else:
        j = int(np.argmax(v))
        new[0], src[0] = v[j], j
    return new, src


def _viterbi(E: np.ndarray, starts: np.ndarray, grid: np.ndarray, prior: np.ndarray, P: Params):
    n, D = E.shape
    g = P.grid_s
    NEG = -np.inf
    Vr = E[0] + prior
    Vd = np.full(D, -P.p_del_enter - P.p_del_line)
    bpr_t = np.zeros((n, D), np.int8)
    bpr_k = np.zeros((n, D), np.int64)
    bpd_t = np.zeros((n, D), np.int8)
    bpd_k = np.zeros((n, D), np.int64)
    ar = np.arange(D)
    for i in range(1, n):
        gap = float(starts[i] - starts[i - 1])
        slack = gap - max(P.min_gap_s, P.min_rate * gap)  # mapped start may move back at most this much
        best = np.full(D, NEG)
        bt = np.zeros(D, np.int8)
        bk = ar.copy()
        for dlt in range(-P.drift_steps, P.drift_steps + 1):
            if dlt * g < -slack:
                continue
            cand = np.full(D, NEG)
            if dlt >= 0:
                cand[dlt:] = Vr[: D - dlt]
            else:
                cand[: D + dlt] = Vr[-dlt:]
            cand -= P.c_drift * abs(dlt)
            better = cand > best
            best = np.where(better, cand, best)
            bk = np.where(better, ar - dlt, bk)
            bt = np.where(better, 0, bt)
        lim = ar + int(np.floor(slack / g))
        valid = lim >= 0
        limc = np.clip(lim, 0, D - 1)
        pm, pa = _prefix_max(Vr)
        cand = np.where(valid, pm[limc] - P.p_jump, NEG)
        better = cand > best
        best = np.where(better, cand, best)
        bk = np.where(better, pa[limc], bk)
        bt = np.where(better, 0, bt)
        pmd, pad = _prefix_max(Vd)
        cand = np.where(valid, pmd[limc], NEG)
        better = cand > best
        best = np.where(better, cand, best)
        bk = np.where(better, pad[limc], bk)
        bt = np.where(better, 1, bt)
        bpr_t[i], bpr_k[i] = bt, bk
        newVr = best + E[i]
        sg = int(round(gap / g))
        fr, sr = _shift_down(Vr, sg)
        fd, sd = _shift_down(Vd, sg)
        fr = fr - P.p_del_enter - P.p_del_line
        fd = fd - P.p_del_line
        use_r = fr >= fd
        Vd = np.where(use_r, fr, fd)
        bpd_t[i] = np.where(use_r, 0, 1)
        bpd_k[i] = np.where(use_r, sr, sd)
        Vr = newVr
    # backtrack
    if Vr.max() >= Vd.max():
        t, k = 0, int(np.argmax(Vr))
        total = float(Vr.max())
    else:
        t, k = 1, int(np.argmax(Vd))
        total = float(Vd.max())
    ks = np.zeros(n, np.int64)
    dels = np.zeros(n, bool)
    for i in range(n - 1, -1, -1):
        ks[i], dels[i] = k, t == 1
        if i == 0:
            break
        if t == 0:
            t, k = int(bpr_t[i, k]), int(bpr_k[i, k])
        else:
            t, k = int(bpd_t[i, k]), int(bpd_k[i, k])
    return grid[ks], dels, total


# ====================================================================== segments, confidence

def _scaled(tpl: Template, r: float) -> Template:
    if r == 1.0:
        return tpl
    return Template(starts=tpl.starts * r, ends=tpl.ends * r, sung_end=tpl.sung_end * r, conf_end=tpl.conf_end * r,
                    gap_lo=tpl.gap_lo * r, gap_hi=tpl.gap_hi * r, gap_before=tpl.gap_before * r,
                    word_starts=[np.asarray(w) * r for w in tpl.word_starts], has_words=tpl.has_words,
                    texts=tpl.texts, src=tpl.src)


def _theil_sen(t: np.ndarray, d: np.ndarray) -> float:
    if t.size < 3:
        return 0.0
    i, j = np.triu_indices(t.size, 1)
    dt = t[j] - t[i]
    ok = dt > 1.0
    if not ok.any():
        return 0.0
    return float(np.median((d[j] - d[i])[ok] / dt[ok]))


def _decoys(tpl: Template, rows: np.ndarray, rng: np.random.Generator, k: int) -> list[Template]:
    """Null templates: the same lines with their (interval, sung length) pairs shuffled. This keeps the
    song's own rhythm statistics (incl. long section breaks), so a decoy is as 'song-like' as the real
    template and only the actual order of the timing pattern is destroyed."""
    s = tpl.starts[rows]
    if s.size < 2:
        return []
    ints = np.diff(s)
    sung = (tpl.sung_end - tpl.starts)[rows]
    out = []
    med = float(np.median(ints))
    brk = ints > 1.6 * med   # section breaks
    for j in range(k):
        if j % 2 == 0 or brk.sum() == 0 or (~brk).sum() < 3:
            perm = rng.permutation(ints.size)
        else:  # structure-keeping decoy: breaks stay where they are, lines shuffle inside sections
            perm = np.arange(ints.size)
            nb = np.flatnonzero(~brk)
            perm[nb] = rng.permutation(nb)
        iv = ints[perm]
        st = s[0] + np.concatenate([[0.0], np.cumsum(iv)])
        sg = np.concatenate([sung[:-1][perm], sung[-1:]])
        sg = np.maximum(np.minimum(sg, np.concatenate([iv, [5.0]]) * 0.95), 0.3)
        se = st + sg
        ce = st + np.maximum(0.25, 0.7 * sg)
        prev = np.concatenate([[-np.inf], se[:-1]])
        glo = np.where(np.isfinite(prev), prev + 0.35, st - 3.0)
        ghi = st - 0.25
        gb = np.where(np.isfinite(prev), st - prev, 99.0)
        words, hw = [], tpl.has_words
        if hw:  # each decoy line keeps a real line's word train (relative to its start): fair word evidence
            src = np.concatenate([rows[:-1][perm], rows[-1:]])
            for k, i in enumerate(src):
                words.append(np.asarray(tpl.word_starts[i]) - tpl.starts[i] + st[k])
        src_rows = np.concatenate([rows[:-1][perm], rows[-1:]])
        real_src = tpl.src[src_rows] if tpl.src is not None else src_rows
        out.append(Template(starts=st, ends=np.concatenate([st[1:], [st[-1] + 5]]), sung_end=se, conf_end=ce,
                            gap_lo=glo, gap_hi=ghi, gap_before=gb, word_starts=words, has_words=hw,
                            texts=tpl.texts, src=real_src))
    return out


def _profile(ev: _Evidence, tpl: Template, rows: np.ndarray, base: np.ndarray, deltas: np.ndarray):
    off = base[:, None] + deltas[None, :]
    E, cover = ev.template(tpl, off, rows)
    return E.sum(axis=0), cover


def _fair_max(S: np.ndarray, cover: np.ndarray, need: int, mask=None) -> float:
    """Max of a lag profile over lags that keep >= `need` lines on captured audio. Without this a template
    could hang its bad lines off the edge of the capture (unknown = no penalty) and keep only good ones."""
    ok = (cover >= Params.min_cover).sum(axis=0) >= need
    if mask is not None:
        ok &= mask
    return float(S[ok].max()) if ok.any() else -np.inf


def _score_segment(ev: _Evidence, tpl: Template, seg: Segment, rows: np.ndarray, deltas: np.ndarray,
                   rng: np.random.Generator, P: Params) -> None:
    base = seg.a + seg.b * (tpl.starts[rows] - seg.tm)
    S, cover = _profile(ev, tpl, rows, base, deltas)
    obs_rows = cover[:, int(np.argmin(np.abs(deltas)))] >= P.min_cover
    seg.n_obs = int(obs_rows.sum())
    if seg.n_obs < 2:
        return
    near = np.abs(deltas) <= 0.15 + 1e-9
    far = np.abs(deltas) >= P.alias_s
    seg.peak = float(S[near].max())
    seg.runner = max(0.0, _fair_max(S, cover, seg.n_obs, far))
    okl = (cover >= P.min_cover).sum(axis=0) >= seg.n_obs
    if okl.sum() > 20:
        med = float(np.median(S[okl]))
        mad = float(np.median(np.abs(S[okl] - med))) * 1.4826
        seg.prom = (seg.peak - med) / max(mad, 1e-3)
    peaks = []
    k = seg.n_obs
    for dt in _decoys(tpl, np.arange(tpl.n), rng, P.n_decoys):
        # Null with the same freedom the DP had: a shuffled version of the WHOLE song, best run of k
        # consecutive fully-captured lines at the best lag (the real segment was also picked from anywhere)
        dbase = seg.a + seg.b * (dt.starts - seg.tm)
        Ed, cd = ev.template(dt, dbase[:, None] + deltas[None, :])
        ob = cd >= P.min_cover
        if dt.n < k:
            continue
        # per lag: captured lines first (stable order), then runs of k consecutive captured lines
        order = np.argsort(~ob, axis=0, kind="stable")
        Eo = np.take_along_axis(np.where(ob, Ed, 0.0), order, axis=0)
        ce = np.concatenate([np.zeros((1, deltas.size)), np.cumsum(Eo, axis=0)])
        w = ce[k:] - ce[:-k]
        end = np.arange(k, dt.n + 1)[:, None]
        valid = end <= ob.sum(axis=0)[None, :]
        if valid.any():
            peaks.append(float(w[valid].max()))
    zs = []
    for grp in (peaks[0::2], peaks[1::2]):  # full shuffles, structure-keeping shuffles: the harder null wins
        g = np.array(grp)
        if g.size >= 3:
            mu, sd = float(g.mean()), float(g.std())
            zs.append((seg.peak - mu) / max(sd, 0.05 * abs(mu), 0.05))
    seg.z = min(zs) if zs else 0.0
    seg.margin = (seg.peak - seg.runner) / max(seg.peak, 1e-6) if seg.peak > 0 else -1.0
    zf = 1.0 / (1.0 + np.exp(-1.5 * (seg.z - P.z_center)))
    mf = float(np.clip(seg.margin / P.margin_full, 0.0, 1.0))
    nf = min(1.0, seg.n_obs / P.n_full)
    seg.conf = float(zf * mf * nf)


def _units(tpl: Template, rows: np.ndarray, gap_s: float) -> list[np.ndarray]:
    """Phrase units: consecutive lines without a real pause between them are ONE unit of evidence."""
    out, cur = [], []
    for i in rows:
        if cur and tpl.gap_before[i] >= gap_s:
            out.append(np.array(cur))
            cur = []
        cur.append(int(i))
    if cur:
        out.append(np.array(cur))
    return out


def _sprt_core(E: np.ndarray, obs: np.ndarray, units: list, deltas: np.ndarray, P: Params) -> dict:
    """Sequential probability ratio test over cross-validated phrase-unit evidence.

    E, obs: (lines x lags) evidence / captured flags; units: lists of row indexes (phrase units).
    Each unit u is scored at the lag its *other* units prefer (leave-one-out argmax of the lag profile), so
    a unit is never judged at an offset it helped choose. Its null distribution is the same unit at every
    other lag >= alias_s away inside the capture: time-shifted placements and placements on other sections
    of the same song (wrong-section decoys). z_u = (E_u - median) / robust sd. LLR_u for H1: z ~ N(mu1, 1)
    vs H0: z ~ N(0, 1) is mu1 z - mu1^2 / 2, clipped. Wald thresholds from (alpha, beta). Locking also
    needs lock_inf informative units that are not all adjacent."""
    out = {"llr": 0.0, "n_units": 0, "n_inf": 0, "state": "measuring", "lag": None}
    Eu, Ou = [], []
    for u in units:
        Eu.append(np.where(obs[u], E[u], 0.0).sum(axis=0))
        Ou.append(obs[u].all(axis=0))
    if len(Eu) < 2:
        return out
    Eu, Ou = np.array(Eu), np.array(Ou)
    # units captured at the hypothesis (lag 0); lags are compared only where all of them stay captured
    i0 = int(np.argmin(np.abs(deltas)))
    live = Ou[:, i0]
    out["n_units"] = int(live.sum())
    if out["n_units"] < 2:
        return out
    ok = Ou[live].all(axis=0)
    S = Eu[live].sum(axis=0)
    kbest = int(np.argmax(np.where(ok, S, -np.inf)))
    out["lag"] = float(deltas[kbest])
    llr, inf_idx = 0.0, []
    for j in np.flatnonzero(live):
        k = int(np.argmax(np.where(ok, S - Eu[j], -np.inf)))
        far = Ou[j] & (np.abs(deltas - deltas[k]) >= P.alias_s)
        if far.sum() < 10:
            continue
        null = Eu[j][far]
        med = float(np.median(null))
        sd = max(float(np.median(np.abs(null - med))) * 1.4826, 0.05)
        z = (float(Eu[j][k]) - med) / sd if Ou[j][k] else 0.0
        llr += float(np.clip(P.sprt_mu1 * z - P.sprt_mu1 ** 2 / 2, -P.sprt_clip, P.sprt_clip))
        if z >= P.inf_z and abs(deltas[k] - deltas[kbest]) <= 0.25:
            inf_idx.append(int(j))
    out["llr"], out["n_inf"] = llr, len(inf_idx)
    out["spread"] = bool(inf_idx) and (max(inf_idx) - min(inf_idx) + 1) > len(inf_idx)
    out["state"] = _sprt_state(llr, len(inf_idx), out["spread"], P)
    return out


def _sprt_state(llr: float, n_inf: int, spread: bool, P: Params) -> str:
    a_lock = np.log((1 - P.sprt_beta) / P.sprt_alpha)
    a_prov = np.log((1 - P.sprt_beta) / P.sprt_alpha_prov)
    b_rej = np.log(P.sprt_beta / (1 - P.sprt_alpha))
    if llr >= a_lock and n_inf >= P.lock_inf and (spread or n_inf >= P.lock_inf + 1):
        return "locked"
    if llr >= a_prov and n_inf >= P.prov_inf:
        return "provisional"
    if llr <= b_rej:
        return "rejected"
    return "measuring"


def _prior_surcharge(d: float, priors: list, P: Params) -> float:
    """ln(prior density at the most expected offset / prior density at d) for the prior
    w * N(nearest expected offset, prior_sd) + (1 - w) * Uniform(lag range)."""
    width = max(10.0, P.lag_hi_s - P.lag_lo_s)
    def dens(x):
        g = max(np.exp(-0.5 * ((x - p) / P.prior_sd) ** 2) for p in priors) / (np.sqrt(2 * np.pi) * P.prior_sd)
        return P.prior_w * g + (1 - P.prior_w) / width
    best = max(dens(p) for p in priors)
    return float(max(0.0, np.log(best / dens(d))))


def _sprt_segment(ev: _Evidence, tpl: Template, seg: Segment, deltas: np.ndarray, P: Params,
                  priors: list) -> dict:
    """SPRT for one segment's hypothesis over ALL captured lines inside its lyric span (deleted ones
    included), leave-one-out per phrase unit; lag search over `deltas` around the segment fit."""
    rows = np.arange(seg.first, seg.last + 1)
    base = seg.a + seg.b * (tpl.starts[rows] - seg.tm)
    E, cover = ev.template(tpl, base[:, None] + deltas[None, :], rows)
    obs = cover >= P.min_cover
    keep = np.flatnonzero(obs.any(axis=1))
    if keep.size < 2:
        return {"llr": 0.0, "n_units": 0, "n_inf": 0, "state": "measuring", "lag": None}
    units = [np.array(u) - seg.first for u in _units(tpl, rows[keep], P.unit_gap_s)]
    out = _sprt_core(E, obs, units, deltas, P)
    if out["lag"] is not None:
        d0 = seg.a - seg.b * seg.tm + out["lag"]
        out["prior_pen"] = _prior_surcharge(d0, priors, P)
        out["llr"] -= out["prior_pen"]
        if abs(out["lag"]) > 0.3:  # the units prefer another offset than the segment fit: no support
            out["n_inf"] = 0
        out["state"] = _sprt_state(out["llr"], out["n_inf"], out.get("spread", False), P)
    return out


def _sprt_global(ev: _Evidence, tpl: Template, rate: float, grid: np.ndarray, P: Params,
                 priors: list | None = None) -> dict:
    """SPRT for one global hypothesis t_media = rate * t + d over ALL captured lines (not a DP-chosen
    subset: picking which lines form a segment would bias every unit's evidence upward)."""
    off = (rate - 1.0) * tpl.starts[:, None] + grid[None, :]
    E, cover = ev.template(tpl, off)
    obs = cover >= P.min_cover
    rows = np.flatnonzero(obs.any(axis=1))
    if rows.size < 2:
        return {"llr": 0.0, "n_units": 0, "n_inf": 0, "state": "measuring", "lag": None}
    units = [np.array(u) for u in _units(tpl, rows, P.unit_gap_s)]
    out = _sprt_core(E, obs, units, grid, P)
    if priors and out["lag"] is not None:
        out["prior_pen"] = _prior_surcharge(out["lag"], priors, P)
        out["llr"] -= out["prior_pen"]
        out["state"] = _sprt_state(out["llr"], out["n_inf"], out.get("spread", False), P)
    return out


def _score_local(ev: _Evidence, tpl: Template, seg: Segment, rows: np.ndarray, priors: list, rng, P: Params) -> float:
    """Near-prior confidence (fast early lock): when the segment offset sits within +-local_s of a prior
    offset (0 = same timing as the LRC; or the media-vs-LRC duration gap = intro), the hypothesis space is
    only that small window, so the null is: shuffled versions of THIS segment's lines, best lag inside the
    same window. Much smaller look-elsewhere than the song-level null, so a few clear phrases can lock."""
    near = [p for p in priors if abs(seg.a - p) <= P.local_s]
    if not near or seg.n_obs < P.local_min_obs:
        return 0.0
    p = min(near, key=lambda q: abs(seg.a - q))
    deltas = np.arange(p - P.local_s, p + P.local_s + 1e-9, P.grid_s) - seg.a
    base = seg.a + seg.b * (tpl.starts[rows] - seg.tm)
    S, cover = _profile(ev, tpl, rows, base, deltas)
    k = seg.n_obs
    ok = (cover >= P.min_cover).sum(axis=0) >= k
    if not ok.any():
        return 0.0
    at = np.abs(deltas) <= 0.15 + 1e-9
    peak = float(S[at & ok].max()) if (at & ok).any() else -np.inf
    far = ok & (np.abs(deltas) >= P.local_alias_s)
    runner = float(S[far].max()) if far.any() else 0.0
    if not np.isfinite(peak) or peak <= 0 or float(S[ok].max()) > peak + 1e-9:
        return 0.0
    obs = rows[cover[:, int(np.argmin(np.abs(deltas)))] >= P.min_cover]
    peaks = []
    for dt in _decoys(tpl, obs, rng, P.n_decoys):
        dbase = seg.a + seg.b * (dt.starts - seg.tm)
        Sd, cd = _profile(ev, dt, np.arange(dt.n), dbase, deltas)
        okd = (cd >= P.min_cover).sum(axis=0) >= min(k, dt.n)
        if okd.any():
            peaks.append(float(Sd[okd].max()))
    if len(peaks) < 6:
        return 0.0
    g = np.array(peaks)
    z = (peak - g.mean()) / max(g.std(), 0.05 * abs(g.mean()), 0.05)
    margin = (peak - runner) / peak
    seg.z_local = float(z)
    zf = 1.0 / (1.0 + np.exp(-1.5 * (z - P.local_z_center)))
    return float(zf * np.clip(margin / P.local_margin_full, 0.0, 1.0) * min(1.0, k / P.local_min_obs))


def _cusum_split(path: np.ndarray, dels: np.ndarray, E: np.ndarray, cover: np.ndarray, grid: np.ndarray,
                 P: Params) -> np.ndarray:
    """Change-point check for edited videos (binary segmentation on the alignment likelihood).

    Inside every run of kept lines, try every split point j: best constant lag for lines < j plus best
    constant lag for lines >= j, against the best single lag for the run (lags within +-cusum_win_s of the
    path; prefix sums over lines make this O(lines x lags)). The best split is taken if it gains more than
    cusum_gain (a likelihood-ratio threshold, well above the Viterbi's own jump cost) and both sides have
    >= cusum_min_obs captured lines; the scan recurses into both sides (max cusum_max splits). It catches
    sustained shifts the Viterbi did not take when per-line evidence is weak; whether a resulting segment is
    trusted is still decided by the normal segment tests."""
    path = path.copy()
    D = grid.size
    K = int(round(P.cusum_win_s / P.grid_s))
    obs = cover >= P.min_cover

    def best_split(rows: np.ndarray):
        if rows.size < 2 * P.cusum_min_obs:
            return None
        g0 = int(np.clip(round((float(np.median(path[rows])) - grid[0]) / P.grid_s), 0, D - 1))
        lo, hi = max(0, g0 - K), min(D, g0 + K + 1)
        Er = np.where(obs[rows, lo:hi], E[rows, lo:hi], 0.0)
        C = np.concatenate([np.zeros((1, hi - lo)), np.cumsum(Er, axis=0)])
        nobs = np.concatenate([[0], np.cumsum(obs[rows, g0])])
        whole = float(C[-1].max())
        best = None
        for j in range(P.cusum_min_obs, rows.size - P.cusum_min_obs + 1):
            if nobs[j] < P.cusum_min_obs or nobs[-1] - nobs[j] < P.cusum_min_obs:
                continue
            left, right = C[j], C[-1] - C[j]
            gain = float(left.max() + right.max()) - whole
            if best is None or gain > best[0]:
                best = (gain, j, lo + int(np.argmax(left)), lo + int(np.argmax(right)))
        if best is None or best[0] < P.cusum_gain or abs(best[2] - best[3]) * P.grid_s < P.seg_split_s:
            return None
        return best

    kept = np.flatnonzero(~dels)
    stack = [kept]
    splits = 0
    while stack and splits < P.cusum_max:
        rows = stack.pop()
        b = best_split(rows)
        if b is None:
            continue
        _, j, gl, gr = b
        path[rows[:j]] = grid[gl]
        path[rows[j:]] = grid[gr]
        splits += 1
        stack += [rows[:j], rows[j:]]
    return path


def _refine_phrase_onsets(prep: Prepared, tpl: Template, seg: Segment, rows: np.ndarray, P: Params,
                          cache: dict) -> None:
    """Final fine offset from vocal PHRASE onsets (the legacy estimator's measurement, inside the engine):
    every captured line start (at the segment offset) is matched to the nearest phrase onset within
    [-refine_lo_s, +refine_hi_s]; with >= 4 matches and MAD <= 150 ms the segment moves by their median.
    The engine still decides WHETHER and WHERE (coarse) to lock; this only sets the last ~100 ms."""
    if rows.size < 4:
        return
    if "on" not in cache:
        from ..autosync import detect_onsets
        raw = cache.get("db")
        if raw is None:
            return
        cache["on"] = detect_onsets(raw) + prep.t0
    on = cache["on"]
    if on.size == 0:
        return
    d = []
    for i in rows:
        t = tpl.starts[i] + seg.offset_at(tpl.starts[i])
        c = on[(on > t - P.refine_lo_s) & (on < t + P.refine_hi_s)]
        if c.size:
            d.append(float(c[np.argmin(np.abs(c - t))] - t))
    if len(d) < 4:
        return
    d = np.array(d)
    med = float(np.median(d))
    mad = float(np.median(np.abs(d - med)))
    if mad <= 0.15 and abs(med) <= P.refine_hi_s:
        seg.a += med
        seg.refined = max(seg.refined, len(d))


def _decide(sg: Segment, P: Params, anchored: bool) -> str:
    """Two independent tests must agree before anything is shown with confidence:
      - the SPRT over cross-validated phrase units (global hypothesis), with a prior-odds surcharge for
        offsets far from the expected ones (0 / the media-vs-LRC duration gap);
      - the song-level decoy test (segment's z against shuffled whole-song decoys).
    locked: SPRT locked and decoy conf >= lock_conf. provisional: SPRT >= provisional and decoy z >= prov_z.
    Segments of an edited video that do not carry the global hypothesis lock through the anchored decoy test
    only while another segment is locked. A rejected SPRT always means measuring (offset 0)."""
    decoy_ok = sg.conf >= P.lock_conf and sg.n_obs >= P.min_obs
    if P.decision == "decoy":
        return "locked" if decoy_ok else "measuring"
    if sg.z >= P.strong_z and sg.margin >= P.strong_margin and sg.n_obs >= P.strong_obs:
        # overwhelming song-level evidence (max decoy z in 900 real wrong-song trials: 6.95, and never with
        # margin >= 0.5); the per-unit SPRT can reject such fits when the LRC's line timing is locally sloppy
        return "locked"
    if sg.sprt == "rejected":
        return "measuring"
    if sg.sprt == "locked" and decoy_ok:
        return "locked"
    if (sg.sprt in ("locked", "provisional") and sg.z >= P.prov_z and sg.n_obs >= P.prov_obs
            and min(abs(sg.a - sg.b * sg.tm - p) for p in sg.priors) <= P.prov_band_s):
        # provisional only near an expected offset (same timing as the LRC, or the media-vs-LRC duration
        # gap): on 900 real wrong-song trials this cut provisional false alarms from 36 to 6; offsets far
        # from the prior (long MV intros, edits) need the full lock
        return "provisional"
    if sg.sprt == "none" and anchored and decoy_ok:
        return "locked"
    return "measuring"


def _refine(ev: _Evidence, tpl: Template, i: int, d: float, P: Params) -> float | None:
    fps = ev.prep.fps
    k = int(round(P.refine_s * fps))
    c = int(round((tpl.starts[i] + d - ev.prep.t0) * fps))
    lo, hi = c - k, c + k + 1
    if lo < 0 or hi > ev.N or not ev.prep.cov[lo:hi].all():
        return None
    r = ev.R[lo:hi] - 0.15 * np.abs(np.arange(-k, k + 1)) / k
    j = int(np.argmax(r))
    if ev.R[lo + j] < P.refine_min_peak or j in (0, 2 * k):
        return None
    return d + (j - k) / fps


# ====================================================================== entry point

def lag_range(tpl: Template, media_duration_s: float | None, lrc_duration_s: float | None,
              P: Params) -> tuple[float, float]:
    lo, hi = P.lag_lo_s, P.lag_hi_s
    if media_duration_s and tpl.n:
        lrc_d = lrc_duration_s or float(tpl.ends[-1])
        gap = media_duration_s - lrc_d
        # a media longer than the LRC can hide a long intro; a much SHORTER media is a trimmed or wrong
        # version: the floor is not extended (wrong-song trials found false locks at -90 s that way)
        hi = max(hi, min(gap + 15.0, P.max_intro_s))
    return max(-P.max_abs_lag_s, lo), min(P.max_abs_lag_s, hi)


def align(feats: dict, lines=None, *, template: Template | None = None, media_duration_s: float | None = None,
          lrc_duration_s: float | None = None, params: Params | None = None, prepared: Prepared | None = None,
          seed: int = 7) -> AlignResult:
    """Align lyrics to features (see module doc). `feats`: {t0 (s), fps, vocal_db (NaN = unknown), onset?}."""
    P = params or Params()
    t_start = time.perf_counter()
    tpl = template if template is not None else build_template(lines)
    prep = prepared if prepared is not None else prepare(feats, use_flux=P.use_flux, onset_db=P.onset_db)
    n = tpl.n
    res = AlignResult(ok=False, reason="", covered_s=prep.covered_s, has_vocals=prep.has_vocals,
                      line_offset=np.full(n, np.nan), line_refined=np.full(n, np.nan),
                      line_deleted=np.zeros(n, bool), line_obs=np.zeros(n, bool), line_conf=np.zeros(n))
    if n < 2:
        res.reason = "too_few_lines"
    elif prep.covered_s < 8.0:
        res.reason = "too_little_audio"
    elif not prep.has_vocals:
        res.reason = "no_vocal_evidence"
    if res.reason:
        res.elapsed_ms = (time.perf_counter() - t_start) * 1000
        return res
    ev = _Evidence(prep, P)
    ev.phon_setup(tpl)
    lo, hi = lag_range(tpl, media_duration_s, lrc_duration_s, P)
    grid = np.arange(lo, hi + 1e-9, P.grid_s)
    d_prior = 0.0
    if media_duration_s and n:
        d_prior = media_duration_s - (lrc_duration_s or float(tpl.ends[-1]))
    prior = -P.prior_per_s * np.minimum(np.abs(grid), np.abs(grid - d_prior))
    if P.prior_center_s is not None:  # A9 Gaussian prior (vocal onset / duration gap)
        prior = prior - P.prior_weight * 0.5 * ((grid - P.prior_center_s) / max(P.prior_sigma_s, 0.5)) ** 2
    # global playback rate (sped-up / slowed uploads): the whole lyric timeline is scaled, so a wrong song
    # cannot bend the mapping line by line to fit; a non-1 rate must pay for itself in total score
    best = None
    for r in P.rates:
        tr = _scaled(tpl, r)
        E_r, cover_r = ev.template(tr, np.broadcast_to(grid, (n, grid.size)))
        path_r, dels_r, total = _viterbi(E_r, tr.starts, grid, prior, P)
        total -= P.rate_pen * abs(r - 1.0) / 0.01
        if best is None or total > best[0] + 1e-9:
            best = (total, r, path_r, dels_r, cover_r, E_r)
    _, rate, path, dels, cover, E_best = best
    if P.cusum:
        path = _cusum_split(path, dels, E_best, cover, grid, P)
    res.rate = rate

    # segments: runs of kept lines without jumps (path offsets are relative to the rate-scaled lyric times)
    segs: list[list[int]] = []
    prev = None
    for i in range(n):
        if dels[i]:
            prev = None
            continue
        if prev is None or abs(path[i] - path[prev]) > P.seg_split_s:
            segs.append([i])
        else:
            segs[-1].append(i)
        prev = i
    gi = np.clip(np.rint((path - lo) / P.grid_s).astype(np.int64), 0, grid.size - 1)
    obs_path = cover[np.arange(n), gi] >= P.min_cover
    rng = np.random.default_rng(seed)
    deltas = np.arange(lo - hi, hi - lo + 1e-9, P.grid_s)
    deltas = deltas[(deltas >= -30.0) & (deltas <= 30.0)]
    out_segs = []
    onset_cache: dict = {}
    if P.refine_legacy and feats is not None and feats.get("vocal_db") is not None:
        vdb = np.asarray(feats["vocal_db"], dtype=np.float64)
        fin = vdb[np.isfinite(vdb)]
        if fin.size:
            onset_cache["db"] = np.where(np.isfinite(vdb), vdb, float(np.percentile(fin, 5)))
    for rows in segs:
        rows = np.array(rows)
        ob = rows[obs_path[rows]]
        tm = float(np.median(tpl.starts[rows]))
        b = rate - 1.0
        a_scaled = float(np.median(path[ob])) if ob.size else float(np.median(path[rows]))
        a = a_scaled + b * tm  # offset(t) = r t + a_scaled - t = a + b (t - tm)
        seg = Segment(first=int(rows[0]), last=int(rows[-1]), lyr_t0=float(tpl.starts[rows[0]]),
                      lyr_t1=float(tpl.ends[rows[-1]]), a=a, b=b, tm=tm, n_lines=int(rows.size), n_obs=int(ob.size))
        if ob.size >= 2:
            _score_segment(ev, tpl, seg, rows, deltas, rng, P)
            if P.local_s > 0 and seg.conf < P.lock_conf:
                c_loc = _score_local(ev, tpl, seg, rows, [0.0, d_prior], rng, P)
                if c_loc > seg.conf:
                    seg.conf, seg.local = c_loc, True
        # onset refinement of each observed line around the segment fit
        ref = []
        for i in rows:
            d = seg.offset_at(tpl.starts[i])
            res.line_offset[i] = d
            res.line_obs[i] = obs_path[i]
            if obs_path[i]:
                r = _refine(ev, tpl, int(i), d, P)
                if r is not None:
                    res.line_refined[i] = r
                    ref.append(r - d)
        seg.refined = len(ref)
        if len(ref) >= 3:
            shift = float(np.median(ref))
            if abs(shift) <= P.refine_s:
                seg.a += shift
                for i in rows:
                    res.line_offset[i] = seg.offset_at(tpl.starts[i])
        if P.refine_legacy:
            _refine_phrase_onsets(prep, tpl, seg, rows[obs_path[rows]], P, onset_cache)
            for i in rows:
                res.line_offset[i] = seg.offset_at(tpl.starts[i])
        for i in rows:
            res.line_conf[i] = seg.conf * (1.0 if np.isfinite(res.line_refined[i]) else 0.7)
        out_segs.append(seg)
    # Conditional confidence: once one segment proves the lyrics match this audio (anchor), the other
    # segments only have to pin their own offset (no aliasing, clear peak); the song-level null is done.
    anchor = [s for s in out_segs if s.conf >= P.anchor_conf and s.n_obs >= P.anchor_obs]
    if anchor:
        for s in out_segs:
            if s in anchor or s.n_obs < P.anchor_seg_obs or s.z < P.anchor_min_z:
                continue
            # an edit must pay for itself: the segment's own offset must beat simply continuing the
            # nearest anchor's mapping by at least the jump cost (no edit at the edge of the capture)
            near_a = min(anchor, key=lambda a: min(abs(a.first - s.last), abs(s.first - a.last)))
            rows = np.array([i for i in range(s.first, s.last + 1) if not dels[i]])
            cont = near_a.a + near_a.b * (tpl.starts[rows] - near_a.tm)
            own = s.a + s.b * (tpl.starts[rows] - s.tm)
            e_cont, _ = ev.template(tpl, cont[:, None], rows)
            e_own, _ = ev.template(tpl, own[:, None], rows)
            if float(e_own.sum() - e_cont.sum()) < P.p_jump:
                continue
            pf = 1.0 / (1.0 + np.exp(-1.5 * (s.prom - 3.0)))
            c2 = 0.9 * pf * float(np.clip(s.margin / 0.25, 0.0, 1.0)) * min(1.0, s.n_obs / 6.0)
            if c2 > s.conf:
                s.conf = float(c2)
                for i in range(s.first, s.last + 1):
                    if not dels[i]:
                        res.line_conf[i] = s.conf * (1.0 if np.isfinite(res.line_refined[i]) else 0.7)
    res.line_deleted = dels
    res.segments = out_segs
    res.sprt = None
    for sg in out_segs:
        sg.sprt = "none"
        sg.priors = [0.0, d_prior] + ([P.prior_center_s] if P.prior_center_s is not None else [])
        if P.decision != "decoy" and sg.n_obs >= 2:
            g = _sprt_segment(ev, tpl, sg, deltas, P, [0.0, d_prior])
            sg.sprt, sg.llr, sg.n_units, sg.n_inf = g["state"], g["llr"], g["n_units"], g["n_inf"]
            if res.sprt is None or sg.n_obs > res.sprt.get("n_obs", 0):
                res.sprt = dict(g, n_obs=sg.n_obs)
    for sg in out_segs:  # carriers of the global hypothesis first, then anchored edits
        if sg.sprt != "none":
            sg.locked_by = _decide(sg, P, False)
    anchored = any(sg.locked_by == "locked" for sg in out_segs)
    for sg in out_segs:
        if sg.sprt == "none":
            sg.locked_by = _decide(sg, P, anchored)
    res.ok = any(sg.locked_by == "locked" for sg in out_segs)
    res.provisional = (not res.ok) and any(sg.locked_by == "provisional" for sg in out_segs)
    res.reason = "locked" if res.ok else ("provisional" if res.provisional else "weak_evidence")
    res.elapsed_ms = (time.perf_counter() - t_start) * 1000
    return res


# ====================================================================== provisional (progressive) lock

PROV_Z = 2.5
PROV_MARGIN = 0.3
PROV_OBS = 5
PROV_AGREE_S = 0.1


def provisional(res: AlignResult, prev: tuple | None) -> tuple:
    """Progressive early lock. If no segment is locked yet but the best-supported segment has decent
    evidence (z >= PROV_Z vs the song-level null, alias margin >= PROV_MARGIN, >= PROV_OBS captured lines)
    and its offset agrees within PROV_AGREE_S with the same kind of estimate from the previous run (more
    audio since), the segment is locked provisionally (conf raised to the lock threshold, `provisional`).
    Returns the estimate to pass as `prev` next time. Wrong songs / noise wander between runs."""
    cands = [s for s in res.segments if s.z >= PROV_Z and s.margin >= PROV_MARGIN and s.n_obs >= PROV_OBS]
    if not cands:
        return None
    best = max(cands, key=lambda s: (s.n_obs, s.conf))
    est = (best.first, best.offset_at(best.lyr_t0), best.n_obs)
    if res.ok or prev is None:
        return est
    same_lines = abs(prev[0] - best.first) <= 2
    if same_lines and abs(prev[1] - est[1]) <= PROV_AGREE_S and est[2] > prev[2]:
        best.provisional = True
        if best.locked_by == "measuring":
            best.locked_by = "provisional"
            res.provisional = True
            res.reason = "provisional"
    return est
