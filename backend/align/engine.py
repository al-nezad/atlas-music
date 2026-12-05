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
    lag_lo_s: float = -10.0         # default search range (extended by the duration gap)
    lag_hi_s: float = 30.0
    max_abs_lag_s: float = 150.0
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
    balanced: bool = True
    w_sung: float = 0.7             # sung-on-silence must cost more than gap-on-silence earns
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
    z_local: float = 0.0

    def offset_at(self, t_lyr: float) -> float:
        return self.a + self.b * (t_lyr - self.tm)

    @property
    def media_t0(self) -> float:
        return self.lyr_t0 + self.offset_at(self.lyr_t0)

    @property
    def media_t1(self) -> float:
        return self.lyr_t1 + self.offset_at(self.lyr_t1)

    @property
    def locked(self) -> bool:
        return self.conf >= Params.lock_conf and self.n_obs >= Params.min_obs

    def as_dict(self) -> dict:
        return {"lines": [self.first, self.last], "lyr": [round(self.lyr_t0, 2), round(self.lyr_t1, 2)],
                "offset_ms": int(round(self.offset_at(self.lyr_t0) * 1000)), "rate": round(1.0 + self.b, 4),
                "conf": round(self.conf, 3), "n_obs": self.n_obs, "z": round(self.z, 2),
                "margin": round(self.margin, 3), "prom": round(self.prom, 1), "peak": round(self.peak, 3), "refined": self.refined, "local": self.local, "prov": self.provisional}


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

    @property
    def conf(self) -> float:
        return max((s.conf for s in self.segments), default=0.0)

    def segment_at_media(self, t_media: float, locked_only: bool = True) -> Segment | None:
        """Segment whose mapped span contains t_media; between segments the earlier one (until the next
        segment's first line is near); before the first one, the first one."""
        segs = [s for s in self.segments if (s.locked or not locked_only)]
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
                "covered_s": round(self.covered_s, 1), "rate": self.rate, "ms": round(self.elapsed_ms),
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

    def _idx(self, t: np.ndarray) -> np.ndarray:
        return np.clip(np.rint((t - self.prep.t0) * self.prep.fps).astype(np.int64), 0, self.N)

    def lines(self, s, conf_end, gap_lo, gap_hi, gap_before, off: np.ndarray):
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
        obs = cover >= P.min_cover
        return np.where(obs, E, 0.0), cover

    def template(self, tpl: Template, off: np.ndarray, rows=None):
        if rows is None:
            rows = np.arange(tpl.n)
        return self.lines(tpl.starts[rows], tpl.conf_end[rows], tpl.gap_lo[rows], tpl.gap_hi[rows],
                          tpl.gap_before[rows], off)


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
                    word_starts=tpl.word_starts, has_words=tpl.has_words)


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
        out.append(Template(starts=st, ends=np.concatenate([st[1:], [st[-1] + 5]]), sung_end=se, conf_end=ce,
                            gap_lo=glo, gap_hi=ghi, gap_before=gb))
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
        hi = max(hi, gap + 15.0)
        lo = min(lo, gap - 10.0)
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
    lo, hi = lag_range(tpl, media_duration_s, lrc_duration_s, P)
    grid = np.arange(lo, hi + 1e-9, P.grid_s)
    d_prior = 0.0
    if media_duration_s and n:
        d_prior = media_duration_s - (lrc_duration_s or float(tpl.ends[-1]))
    prior = -P.prior_per_s * np.minimum(np.abs(grid), np.abs(grid - d_prior))
    # global playback rate (sped-up / slowed uploads): the whole lyric timeline is scaled, so a wrong song
    # cannot bend the mapping line by line to fit; a non-1 rate must pay for itself in total score
    best = None
    for r in P.rates:
        tr = _scaled(tpl, r)
        E_r, cover_r = ev.template(tr, np.broadcast_to(grid, (n, grid.size)))
        path_r, dels_r, total = _viterbi(E_r, tr.starts, grid, prior, P)
        total -= P.rate_pen * abs(r - 1.0) / 0.01
        if best is None or total > best[0] + 1e-9:
            best = (total, r, path_r, dels_r, cover_r)
    _, rate, path, dels, cover = best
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
    locked = [s for s in out_segs if s.conf >= P.lock_conf and s.n_obs >= P.min_obs]
    res.ok = bool(locked)
    res.reason = "locked" if res.ok else "weak_evidence"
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
        best.conf = max(best.conf, Params.lock_conf)
        best.provisional = True
        res.ok = True
        res.reason = "provisional"
    return est
