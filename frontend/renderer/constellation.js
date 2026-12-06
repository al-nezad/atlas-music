// Atlas Music constellation renderer (Canvas 2D). Contract: contracts/PROTOCOL.md → createConstellation.
// Each word is a small sparkle star with its label; stars are linked by thin lines; the camera glides
// from line to line. Timing comes only from the lyrics payload + lyricsPosMs (never invented here).
import { buildModel, LINK_SEQ, LINK_SEC, LINK_BRIDGE } from './layout.js';
import { createSprites } from './sprites.js';
import { createBackground } from './background.js';
import { createPerf, synthBenchLyrics } from './perf.js';
import { createBorder } from './border.js';
import { BG, FONT_FAMILY, LABEL, LINK } from './theme.js';

const CFG = {
  full: {
    font: 17, weight: 500, gapMin: 28, gapMax: 44, amp: 30, jit: 18, rowDy: 70,
    lineGap: 60, lineMin: 150, meander: 170, meanderMax: 230,
    maxSec: 1, secSameLineOnly: true, maxDist: 150,
    star: 17, redDot: 36, activeScale: 1.9, litScale: 1.28, anchorY: 0.5,
    wrapFrac: 0.62, wrapMin: 280, wrapMax: 760, staticView: 0.55,
  },
  mini: {
    font: 15, weight: 500, gapMin: 18, gapMax: 28, amp: 12, jit: 7, rowDy: 48,
    lineGap: 40, lineMin: 110, meander: 50, meanderMax: 70,
    maxSec: 1, secSameLineOnly: true, maxDist: 95,
    star: 13, redDot: 28, activeScale: 1.6, litScale: 1.2, anchorY: 0.42, // compact bar sits at the bottom
    wrapFrac: 1, wrapMin: 180, wrapMax: 400, staticView: 0.3,
  },
  // tuned for 1920×1080; pixel values are scaled by screen size (fullscreenCfg)
  fullscreen: {
    font: 30, weight: 500, gapMin: 42, gapMax: 64, amp: 46, jit: 26, rowDy: 112,
    lineGap: 90, lineMin: 220, meander: 300, meanderMax: 420,
    maxSec: 1, secSameLineOnly: true, maxDist: 240,
    star: 24, redDot: 56, activeScale: 1.8, litScale: 1.28, anchorY: 0.5,
    wrapFrac: 0.62, wrapMin: 420, wrapMax: 1400, staticView: 0.5,
  },
};
// Screen-filling scatter layout for timed lyrics (one line on screen). Sizes are given at a reference
// viewport and scaled with the window: newborn word ~53 px at 1100×700 (full), ~86 px at 1080p
// (fullscreen), ~31 px in mini; past words ~26/47/18 px. (+20 % per user feedback, 2026-12-05)
const SCATTER = {
  full: { refW: 1100, refH: 700, font: 26, activeScale: 2.0, star: 28, redDot: 54, labelGap: 10 },
  fullscreen: { refW: 1920, refH: 1080, font: 47, activeScale: 1.85, star: 40, redDot: 80, labelGap: 14 },
  mini: { refW: 460, refH: 260, font: 18, activeScale: 1.73, star: 20, redDot: 37, labelGap: 7 },
};
const FS_SCALED = ['font', 'gapMin', 'gapMax', 'amp', 'jit', 'rowDy', 'lineGap', 'lineMin', 'meander', 'meanderMax', 'maxDist', 'star', 'redDot', 'wrapMin', 'wrapMax'];
const BIRTH_MS = 250;     // spark flash duration
const LINK_DRAW_MS = 230; // link from the previous star draws itself
const BG_FULLSCREEN = '#000000';
const DISSOLVE_MS = 400; // previous line fades/scatters out when the next line's first star is born

const ST_UP = 0, ST_ACTIVE = 1, ST_PAST = 2, ST_LIT = 3;
const DISPLAYABLE = new Set(['word_synced', 'line_synced', 'unsynced']);
const clamp01 = (v) => (v < 0 ? 0 : v > 1 ? 1 : v);
const approach = (cur, target, k, dt) => target + (cur - target) * Math.exp(-k * dt);

function readParams() {
  try {
    const p = new URLSearchParams(location.search);
    return { fps: p.get('fps') === '1', bench: p.get('bench') === '1', reduced: p.get('reducedmotion') === '1' };
  } catch {
    return { fps: false, bench: false, reduced: false };
  }
}

export function createConstellation(canvas) {
  const ctx = canvas.getContext('2d', { alpha: false }) || canvas.getContext('2d');
  const params = readParams();
  const perf = params.fps ? createPerf() : null;
  const bg = createBackground();
  let sprites = createSprites(1);

  let W = 0, H = 0, DPR = 1;
  let mode = 'full';
  let track = null, lyricsSrc = null, model = null, wrapUsed = 0, fontUsed = 0, builtW = 0, builtH = 0;
  let destroyed = false, errCount = 0;
  let time = 0, driftT = 0, panPhase = 0;
  let G = 0, ambientAmt = 1;
  let lastPos = null;
  const cam = { x: 0, y: 0, snap: true, fast: 0 };
  const counts = { stars: 0, links: 0, labels: 0 };
  const visLines = [];
  // ---- reused per-frame objects (keep frame() allocation-free) ----
  const stateV = { tx: 0, ty: 0, k: 3.5, ambientT: 1, activeIdx: -1, cur: -1, dissolveLine: -1, dissolveT: 0 };
  const setState = (tx, ty, k, ambientT, activeIdx, cur, dissolveLine, dissolveT) => {
    stateV.tx = tx; stateV.ty = ty; stateV.k = k; stateV.ambientT = ambientT; stateV.activeIdx = activeIdx;
    stateV.cur = cur; stateV.dissolveLine = dissolveLine; stateV.dissolveT = dissolveT;
    return stateV;
  };
  const driftV = { x: 0, y: 0 };
  const linkStyle = [[LINK.seq, 1], [LINK.sec, 0.5], [LINK.bridge, 0.5]];
  const LINK_ORDER = [LINK_SEC, LINK_BRIDGE, LINK_SEQ];
  const boldFonts = new Map(); // quantised to 0.5 px so font strings are built once
  const boldFont = (px) => {
    const q = Math.round(px * 2);
    let f = boldFonts.get(q);
    if (!f) { f = `600 ${(q / 2).toFixed(1)}px ${FONT_FAMILY}`; boldFonts.set(q, f); }
    return f;
  };
  // ---- power / adaptive resolution ----
  let power = 'balanced', frameAcc = 0;
  let reqDpr = 1, dprCap = 2, slowFrames = 0, fastFrames = 0;
  const DPR_MAX = 2, DPR_REDUCED = 1.5, BUDGET_MS = 8;
  const deferred = [];
  const buckets = Array.from({ length: 3 * 8 }, () => []);

  // Text measurement cache (cleared per track).
  const mctx = document.createElement('canvas').getContext('2d');
  const mcache = new Map();
  const measure = (text, font) => {
    const key = font + '\n' + text;
    let v = mcache.get(key);
    if (v === undefined) {
      mctx.font = font;
      v = mctx.measureText(text).width;
      if (mcache.size > 20000) mcache.clear();
      mcache.set(key, v);
    }
    return v;
  };

  // prefers-reduced-motion (+ ?reducedmotion=1 override for testing)
  let reduced = false;
  const mq = typeof matchMedia === 'function' ? matchMedia('(prefers-reduced-motion: reduce)') : null;
  const onMq = () => { reduced = !!params.reduced || !!(mq && mq.matches); };
  onMq();
  if (mq?.addEventListener) mq.addEventListener('change', onMq);

  const border = createBorder();
  let borderAmt = 0;
  let fsCfg = null, fsK = 0;
  const fullscreenCfg = () => {
    const k = Math.max(0.6, Math.min(1.8, Math.min(W / 1920, H / 1080)));
    if (!fsCfg || Math.abs(k - fsK) > 0.04) {
      fsK = k;
      fsCfg = { ...CFG.fullscreen };
      for (const key of FS_SCALED) fsCfg[key] = Math.round(CFG.fullscreen[key] * k * 10) / 10;
      fsCfg.font = Math.max(16, fsCfg.font);
    }
    return fsCfg;
  };
  const cfg = () => (mode === 'fullscreen' ? fullscreenCfg() : CFG[mode] || CFG.full);
  const wrapWidth = () => {
    const c = cfg();
    // leave room for the active word's growth (neighbours are pushed sideways)
    const raw = mode === 'mini' ? W - 150 : W * c.wrapFrac;
    return Math.round(Math.max(c.wrapMin, Math.min(c.wrapMax, raw)));
  };

  const OBSTACLE_SEL = '[data-avoid], .sl-card, .sl-offset, .sl-chip, .sl-mini, .sl-topbar, .sl-fs';
  /** Visible UI panels over the canvas (viewport CSS px). Never throws. */
  function uiObstacles() {
    const out = [];
    try {
      const root = document.getElementById('ui');
      if (!root) return out;
      const seen = new Set(root.querySelectorAll(OBSTACLE_SEL));
      for (const el of root.querySelectorAll('*')) { // anything interactive also blocks
        if (seen.has(el)) continue;
        if (getComputedStyle(el).pointerEvents === 'auto') seen.add(el);
      }
      for (const el of seen) {
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden') continue;
        const r = el.getBoundingClientRect();
        if (r.width < 2 || r.height < 2) continue;
        if (r.width * r.height > 0.4 * W * H) continue; // full-window drag regions / frames
        if (r.right <= 0 || r.bottom <= 0 || r.left >= W || r.top >= H) continue;
        out.push({ left: r.left, top: r.top, right: r.right, bottom: r.bottom });
      }
    } catch { /* ignore */ }
    return out;
  }
  const obstacleKey = () => (mode === 'fullscreen' ? 'fs' : uiObstacles().map((r) => `${r.left | 0},${r.top | 0},${r.right | 0},${r.bottom | 0}`).sort().join(';'));
  let obstaclesBuilt = '', obstacleCheckT = 0, pendingRebuild = false;

  /** Safe area for scatter placement, in screen-centre coordinates (UI overlays avoided). */
  function scatterView() {
    const mx = W * 0.06;
    let top, bottom;
    const avoid = [];
    const R = (x1, y1, x2, y2) => ({ x1: x1 - W / 2, y1: y1 - H / 2, x2: x2 - W / 2, y2: y2 - H / 2 });
    if (mode === 'mini') { top = Math.max(12, H * 0.07); bottom = H - 8; }
    else if (mode === 'fullscreen') { top = H * 0.07; bottom = H * 0.9; }
    else { top = Math.max(48, H * 0.06); bottom = H * 0.94; }
    // Real UI rects (chrome auto-hides by opacity, so faded panels still count). Fullscreen: edges only.
    if (mode !== 'fullscreen') {
      const rects = uiObstacles();
      for (const r of rects) avoid.push(R(r.left - 10, r.top - 10, r.right + 10, r.bottom + 10));
      if (!rects.length && mode === 'full') { // no UI rendered (tests): conservative defaults
        avoid.push(R(0, H - 128, 372, H));
        avoid.push(R(W - 240, H - 118, W, H));
      }
      if (!rects.length && mode === 'mini') avoid.push(R(0, H - 62, W, H));
    }
    return { W, H, safe: { x1: mx - W / 2, y1: top - H / 2, x2: W / 2 - mx, y2: bottom - H / 2 }, avoid };
  }

  function rebuild() {
    model = null;
    if (!lyricsSrc || W < 10 || H < 10) return;
    builtW = W; builtH = H;
    pendingRebuild = false;
    obstaclesBuilt = obstacleKey();
    const timed = lyricsSrc.status === 'word_synced' || lyricsSrc.status === 'line_synced';
    if (timed) {
      const sc = SCATTER[mode] || SCATTER.full;
      const k = Math.max(0.7, Math.min(1.6, Math.min(W / sc.refW, H / sc.refH)));
      const c = { ...cfg(), ...sc, anchorY: 0.5 };
      for (const key of ['font', 'star', 'redDot', 'labelGap']) c[key] = Math.round(sc[key] * k * 10) / 10;
      c.font = Math.max(13, c.font);
      fontUsed = cfg().font; wrapUsed = wrapWidth();
      try {
        model = buildModel(lyricsSrc, { seed: lyricsSrc.track_id ?? '', cfg: c, wrapW: wrapUsed, measure, view: scatterView() });
        if (!model.lines.length) model = null;
        else if (!model.scatter) model = null; // missing timestamps → fall through to static layout
      } catch (e) {
        console.error('[constellation] scatter layout failed', e);
        model = null;
      }
      if (model) { cam.snap = true; return; }
    }
    const c = { ...cfg() };
    if (params.bench) { c.maxSec = 4; c.secSameLineOnly = false; }
    wrapUsed = wrapWidth();
    fontUsed = c.font;
    try {
      model = buildModel(lyricsSrc, { seed: lyricsSrc.track_id ?? '', cfg: c, wrapW: wrapUsed, measure });
      if (!model.lines.length) model = null;
    } catch (e) {
      console.error('[constellation] layout failed', e);
      model = null;
    }
    cam.snap = true;
    panPhase = 0;
  }

  // ---------------------------------------------------------------------------------------------
  // Per-frame state
  // ---------------------------------------------------------------------------------------------

  function scaleOf(m, w, c) {
    const maxS = m.wordTimed ? c.activeScale : c.litScale;
    const pop = !reduced && w.popT < 0.16 ? 0.16 * Math.sin((Math.PI * w.popT) / 0.16) * w.act : 0;
    return 1 + (maxS - 1) * w.act + pop;
  }

  function updateTimed(m, pos, dt) {
    const L = m.lines, n = L.length, mini = mode === 'mini';
    // current line = last line whose start <= pos
    let lo = 0, hi = n - 1, cur = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (m.starts[mid] <= pos) { cur = mid; lo = mid + 1; } else hi = mid - 1;
    }
    // instrumental gap after the current line: 0–5 s keep, 5–10 s fade to 35 %, >10 s ambient
    let gf = 1, gapMs = 0;
    if (cur >= 0 && pos > L[cur].end) {
      gapMs = pos - L[cur].end;
      gf = gapMs < 5000 ? 1 : gapMs < 10000 ? 1 - (0.65 * (gapMs - 5000)) / 5000 : Math.max(0, 0.35 - (0.35 * (gapMs - 10000)) / 2000);
    }
    const nxt = cur + 1 < n ? cur + 1 : -1;
    const preRoll = cur < 0 ? L[0].start - pos : 0;
    const ambientT = (cur >= 0 && gapMs >= 10000) || (cur < 0 && preRoll > 1500) ? 1 : 0;

    // One line on screen (v1.1 §A2): the current line; the previous one only while it dissolves.
    const dissolveT = cur > 0 ? pos - m.starts[cur] : DISSOLVE_MS;
    const dissolving = !params.bench && cur > 0 && dissolveT < DISSOLVE_MS;
    for (let i = 0; i < n; i++) {
      const d = i - cur;
      let la = 0, k = 14;
      if (cur < 0) la = i === 0 ? 1 : 0;
      else if (d === 0) { la = gf; k = 10; }
      else if (d === -1 && dissolving) { la = 1 - dissolveT / DISSOLVE_MS; k = 30; }
      if (params.bench) la = Math.max(la, 0.5);
      m.lineL[i] = approach(m.lineL[i], la, k, dt);
      m.lineS[i] = m.lineL[i];
    }

    // word states — colours/red dot switch on the exact frame; only scale & glow ease
    let activeIdx = -1;
    const W_ = m.words, curEnd = cur >= 0 ? L[cur].end : 0;
    for (let i = 0; i < W_.length; i++) {
      const w = W_[i];
      // birth time: word start (word_synced) or a fast ≤60 ms cascade from line start (line_synced)
      let age;
      if (params.bench) age = 1e9;
      else if (m.wordTimed && w.start != null) age = pos - w.start;
      else {
        const l = L[w.li];
        const j = i - l.w0;
        age = pos - (l.start + j * Math.min(60, 400 / Math.max(1, l.n)));
      }
      m.age[i] = age;
      const born = age >= 0;
      // long lines: an earlier sub-constellation soft-fades when the next group's first star is born
      if (m.scatter && w.li === cur && cur >= 0) {
        const gs = L[cur].grpStarts, g = w.grp;
        let gfT = 1;
        for (let k = g + 1; k < gs.length; k++) if (pos >= gs[k]) { gfT = 1 - clamp01((pos - gs[k]) / DISSOLVE_MS); break; }
        w.gf = gfT;
      } else w.gf = 1;
      // fresh births are animated by age; catch-up after a seek / late load fades in quickly
      if (born && age < BIRTH_MS) w.wv = 1;
      else w.wv = approach(w.wv, born ? 1 : 0, born ? 9 : 18, dt);

      let st;
      if (m.wordTimed && w.start != null && w.end != null) {
        st = pos >= w.end ? ST_PAST : pos >= w.start ? ST_ACTIVE : ST_UP;
      } else {
        st = w.li < cur ? ST_PAST : w.li > cur || cur < 0 ? ST_UP : pos < curEnd ? ST_LIT : ST_PAST;
      }
      if ((st === ST_ACTIVE || st === ST_LIT) && w.st !== st) w.popT = 0;
      if (st === ST_ACTIVE) activeIdx = i;
      w.st = st;
      const target = st === ST_ACTIVE || st === ST_LIT ? 1 : 0;
      w.act = approach(w.act, target, target > w.act ? 22 : 7, dt);
      w.popT += dt;
    }

    // camera follows the current line (not each word)
    let base = cur >= 0 ? cur : 0, k = 3.5;
    if (cur >= 0 && gf === 0 && nxt >= 0) { base = nxt; k = 1.2; }
    let tx = L[base].cx, ty = L[base].cy;
    if (k === 3.5) k = 2.8; // gentle glide to each new line's centre
    if (m.scatter) {
      // words fill the screen: camera stays home, leaning ≤ 4 % toward the newest star
      const nb = activeIdx >= 0 ? m.words[activeIdx] : null;
      tx = nb ? nb.sx0 * 0.04 : 0; ty = nb ? nb.sy0 * 0.04 : 0; k = 1.5;
    }
    return setState(tx, ty, k, ambientT, activeIdx, cur, dissolving ? cur - 1 : -1, dissolveT);
  }

  function updateStatic(m, dt) {
    // unsynced (or no clock): readable static constellation, constant slow pan, no highlight.
    const L = m.lines, n = L.length, mini = mode === 'mini', c = cfg();
    // keep the view filled: the camera centre travels between (first line + margin) and (last line - margin)
    const margin = H * c.staticView * 0.4;
    const top = L[0].cy + margin, bot = L[n - 1].cy - margin, span = bot - top;
    let tx, ty;
    if (span <= 40) {
      ty = (L[0].cy + L[n - 1].cy) / 2;
      tx = L.reduce((s, l) => s + l.cx, 0) / n;
    } else {
      const v = reduced ? 6 : 14; // px/s, independent of playback
      panPhase += (dt * v) / (span / 2);
      ty = top + span * (0.5 - 0.5 * Math.cos(panPhase));
      let i = 0;
      while (i < n - 2 && L[i + 1].cy < ty) i++;
      const a = L[i], b = L[Math.min(n - 1, i + 1)];
      const f = b.cy > a.cy ? clamp01((ty - a.cy) / (b.cy - a.cy)) : 0;
      tx = a.cx + (b.cx - a.cx) * f;
    }
    for (let i = 0; i < n; i++) {
      const d = Math.abs(L[i].cy - cam.y) / Math.max(1, H * 0.5);
      let la = clamp01(mini ? 1.25 - d * 1.7 : 1.35 - d * 1.4);
      let sa = Math.max(la, mini ? 0 : 0.18);
      if (params.bench) { la = Math.max(la, 0.5); sa = Math.max(sa, 0.6); }
      m.lineL[i] = approach(m.lineL[i], la, 6, dt);
      m.lineS[i] = approach(m.lineS[i], sa, 6, dt);
    }
    for (let i = 0; i < m.words.length; i++) {
      const w = m.words[i];
      w.st = ST_UP; w.act = approach(w.act, 0, 7, dt); w.popT += dt;
      m.age[i] = 1e9; w.wv = approach(w.wv, 1, 6, dt); // unsynced: whole constellation, gentle fade-in
    }
    return setState(tx, ty, 3.5, 0, -1, -1, -1, 0);
  }

  // ---------------------------------------------------------------------------------------------
  // Drawing
  // ---------------------------------------------------------------------------------------------

  /** Label alpha from birth: readable immediately with the spark (age in ms; <0 = fading out after a seek).
   *  User feedback 2026-12-05: a delayed fade made words look ~0.3 s late — labels must land on the beat. */
  function labelBirth(m, idx) {
    const age = m.age[idx];
    const w = m.words[idx];
    return w.wv * (w.gf ?? 1) * (age < 0 ? 1 : clamp01(age / 40));
  }

  function drawConstellation(m, ox, oy, c, activeIdx, cur, pos, twAmp, dissLine = -1, dissT = 0) {
    const words = m.words, lines = m.lines;
    const noCull = params.bench;
    const vx1 = -ox - 80, vx2 = W - ox + 80, vy1 = -oy - 80, vy2 = H - oy + 80;
    m.vis.fill(0);
    visLines.length = 0;
    counts.stars = 0; counts.links = 0; counts.labels = 0;

    // visible lines + positions (active growth pushes row neighbours apart, no overlap)
    for (let i = 0; i < lines.length; i++) {
      if (m.lineL[i] * G < 0.004 && m.lineS[i] * G < 0.004) continue;
      const l = lines[i];
      if (!noCull && (l.x2 + 120 < vx1 || l.x1 - 120 > vx2 || l.y2 + 60 < vy1 || l.y1 - 60 > vy2)) continue;
      visLines.push(i);
      // dissolving line: stars/labels drift outward from the line centre and slightly upward
      const sc = i === dissLine ? 1 - (1 - clamp01(dissT / DISSOLVE_MS)) ** 2 : 0;
      if (m.scatter) {
        // star fixed where it was born; label sits on its side and grows away from the star
        for (let idx = l.w0; idx < l.w0 + l.n; idx++) {
          const w = words[idx];
          const s = w.act > 0.001 ? scaleOf(m, w, c) : 1;
          m.sc[idx] = s;
          const hw = (w.w * s) / 2, hh = (w.h * s) / 2;
          let sx = w.sx0, sy = w.sy0;
          if (sc > 0) {
            const jit = reduced ? 3 : 18;
            sx += sx * (reduced ? 0.03 : 0.12) * sc + Math.cos(w.ph) * jit * sc;
            sy += sy * (reduced ? 0.03 : 0.12) * sc + Math.sin(w.ph) * jit * sc - (reduced ? 2 : 12) * sc;
          }
          m.sx[idx] = sx; m.sy[idx] = sy;
          m.px[idx] = sx + w.lx * hw + w.lgx + (w.ly ? w.shift * hw : 0);
          m.py[idx] = sy + w.ly * hh + w.lgy;
          const age = m.age[idx];
          m.wa[idx] = w.wv * w.gf * (age < 0 ? 1 : Math.min(1, age / 60));
          m.vis[idx] = m.wa[idx] > 0.004 ? 1 : 0;
        }
        continue;
      }
      for (const row of l.rows) {
        let tot = 0;
        for (const idx of row) {
          const w = words[idx];
          const s = w.act > 0.001 ? scaleOf(m, w, c) : 1;
          m.sc[idx] = s;
          const e = s > 1.001 ? (w.w * (s - 1)) / 2 + 4 * (s - 1) : 0;
          m.px[idx] = e; // temp: growth half-width
          tot += e;
        }
        let before = 0;
        for (const idx of row) {
          const w = words[idx], e = m.px[idx], s = m.sc[idx];
          const shift = before - (tot - before - e);
          before += e;
          let x = w.x + shift, y = w.y;
          if (sc > 0) {
            const spread = reduced ? 0.04 : 0.16, jit = reduced ? 3 : 16;
            x += (w.x - l.cx) * spread * sc + Math.cos(w.ph) * jit * sc;
            y += (w.y - l.cy) * spread * sc + Math.sin(w.ph) * jit * sc - (reduced ? 2 : 10) * sc;
          }
          m.px[idx] = x; m.py[idx] = y;
          m.sx[idx] = x + w.ox * ((w.w * s) / 2) + w.ox2 * (1 + 0.4 * (s - 1));
          m.sy[idx] = y + w.oy * ((w.h * s) / 2) + w.oy2 * (1 + 0.4 * (s - 1));
          const age = m.age[idx];
          m.wa[idx] = w.wv * (age < 0 ? 1 : Math.min(1, age / 60)); // star: quick appear at birth
          m.vis[idx] = m.wa[idx] > 0.004 ? 1 : 0;
        }
      }
    }

    ctx.setTransform(DPR, 0, 0, DPR, DPR * ox, DPR * oy);

    // crimson nebula behind the focus line
    const focus = cur >= 0 ? lines[cur] : null;
    const nebA = mode === 'fullscreen' ? 0 : focus ? 0.42 * m.lineL[cur] * G : m.lineTimed ? 0.15 * G : 0.28 * G;
    if (nebA > 0.01) {
      const nx = focus ? focus.cx : -ox + W / 2, ny = focus ? focus.cy : -oy + H * c.anchorY;
      const nw = Math.min(1100, W * 1.05), nh = nw * 0.5;
      ctx.globalAlpha = nebA;
      ctx.drawImage(sprites.nebula, nx - nw / 2, ny - nh / 2, nw, nh);
    }

    // links, batched by type × alpha bucket
    for (const b of buckets) b.length = 0;
    const { a: LA, b: LB, t: LT } = m.links;
    for (let k = 0; k < LA.length; k++) {
      const ia = LA[k], ib = LB[k];
      if (!m.vis[ia] || !m.vis[ib]) continue;
      const al = Math.min(m.lineS[words[ia].li], m.lineS[words[ib].li]) * G * Math.min(m.wa[ia], m.wa[ib]);
      if (al < 0.02) continue;
      buckets[LT[k] * 8 + Math.min(7, (al * 8) | 0)].push(k);
    }
    const style = linkStyle;
    linkStyle[0][1] = mode === 'mini' ? 0.8 : mode === 'fullscreen' ? 1.2 : 1;
    for (let ti = 0; ti < 3; ti++) {
      const type = LINK_ORDER[ti];
      ctx.strokeStyle = style[type][0];
      ctx.lineWidth = style[type][1];
      for (let q = 0; q < 8; q++) {
        const list = buckets[type * 8 + q];
        if (!list.length) continue;
        ctx.globalAlpha = (q + 0.5) / 8;
        ctx.beginPath();
        for (const k of list) {
          // the later-born end grows out of the earlier star during its first LINK_DRAW_MS
          let a = LA[k], b = LB[k];
          if (m.age[a] < m.age[b]) { const t = a; a = b; b = t; }
          const f = m.age[b] < 0 ? 1 : Math.min(1, m.age[b] / LINK_DRAW_MS);
          const x0 = m.sx[a], y0 = m.sy[a];
          ctx.moveTo(x0, y0);
          ctx.lineTo(x0 + (m.sx[b] - x0) * f, y0 + (m.sy[b] - y0) * f);
        }
        ctx.stroke();
        counts.links += list.length;
      }
    }

    // line_synced: the current line's links glow together, ambient (non-sequential) pulse
    if (!m.wordTimed && cur >= 0 && words[lines[cur].w0].st === ST_LIT) {
      const l = lines[cur];
      ctx.globalAlpha = m.lineL[cur] * G * (0.55 + 0.2 * Math.sin(time * 1.1)) * (0.4 + 0.6 * words[l.w0].act);
      ctx.strokeStyle = LINK.lit;
      ctx.lineWidth = 0.9;
      ctx.beginPath();
      for (let j = 1; j < l.n; j++) {
        const i0 = l.w0 + j - 1, i1 = l.w0 + j;
        if (m.age[i1] < 0 || !m.vis[i0] || !m.vis[i1]) continue;
        const f = Math.min(1, m.age[i1] / LINK_DRAW_MS);
        ctx.moveTo(m.sx[i0], m.sy[i0]);
        ctx.lineTo(m.sx[i0] + (m.sx[i1] - m.sx[i0]) * f, m.sy[i0] + (m.sy[i1] - m.sy[i0]) * f);
      }
      ctx.stroke();
    }

    // word_synced: glowing link into the active word (draws itself from the previous star)
    if (activeIdx >= 0 && m.vis[activeIdx]) {
      const w = words[activeIdx];
      const la = m.lineL[w.li] * G;
      const prev = activeIdx - 1;
      if (prev >= 0 && words[prev].li === w.li && words[prev].grp === w.grp && m.vis[prev]) {
        const age = m.age[activeIdx];
        const f = age < 0 ? 1 : Math.min(1, age / LINK_DRAW_MS);
        const x0 = m.sx[prev], y0 = m.sy[prev];
        const x1 = x0 + (m.sx[activeIdx] - x0) * f, y1 = y0 + (m.sy[activeIdx] - y0) * f;
        ctx.lineCap = 'round';
        ctx.globalAlpha = la * 0.9 * Math.min(m.wa[prev], m.wa[activeIdx]);
        ctx.strokeStyle = LINK.activeGlow;
        ctx.lineWidth = 5;
        ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
        ctx.strokeStyle = LINK.activeCore;
        ctx.lineWidth = mode === 'fullscreen' ? 2 : 1.6;
        ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
        ctx.lineCap = 'butt';
      }
    }

    // stars
    const baseStar = c.star;
    for (const i of visLines) {
      const Sa = m.lineS[i] * G;
      if (Sa < 0.01) continue;
      const l = lines[i];
      for (let idx = l.w0; idx < l.w0 + l.n; idx++) {
        const wa = m.wa[idx];
        if (wa < 0.004) continue;
        const w = words[idx];
        const tw = 0.5 + 0.5 * Math.sin(time * w.fq + w.ph);
        const size = baseStar * w.starScale * (1 - twAmp * 0.2 + twAmp * 0.4 * tw) * (1 + 0.6 * w.act);
        const alpha = Sa * wa * (w.st === ST_PAST ? 0.92 : 1) * (1 - twAmp * 0.4 * (1 - tw));
        ctx.globalAlpha = alpha > 1 ? 1 : alpha;
        ctx.drawImage(w.st === ST_PAST ? sprites.past : sprites.gold, m.sx[idx] - size / 2, m.sy[idx] - size / 2, size, size);
        counts.stars++;
        const age = m.age[idx];
        if (age >= 0 && age < BIRTH_MS) { // spark flash at birth
          const t = age / BIRTH_MS;
          const fs = baseStar * (1.4 + 2.6 * Math.sqrt(t)) * (reduced ? 0.6 : 1);
          ctx.globalAlpha = Math.min(1, Sa) * (1 - t) * (1 - t) * 0.95;
          ctx.drawImage(sprites.gold, m.sx[idx] - fs / 2, m.sy[idx] - fs / 2, fs, fs);
        }
      }
    }

    // labels: plain ones in one font batch, scaled ones afterwards
    ctx.font = m.font;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    deferred.length = 0;
    let lastStyle = null;
    const upStyle = m.lineTimed ? LABEL.upcoming : LABEL.static;
    for (const i of visLines) {
      const La = m.lineL[i] * G;
      if (La < 0.01) continue;
      const l = lines[i];
      for (let idx = l.w0; idx < l.w0 + l.n; idx++) {
        const lb = labelBirth(m, idx);
        if (lb < 0.004) continue;
        if (m.sc[idx] > 1.01) { deferred.push(idx); continue; }
        const w = words[idx];
        const a = La * lb;
        ctx.globalAlpha = a > 1 ? 1 : a;
        const st = w.st === ST_PAST ? LABEL.past : w.st === ST_ACTIVE ? LABEL.active : w.st === ST_LIT ? LABEL.lit : upStyle;
        if (st !== lastStyle) { ctx.fillStyle = st; lastStyle = st; }
        ctx.fillText(w.text, m.px[idx], m.py[idx]);
        counts.labels++;
      }
    }
    for (const idx of deferred) {
      const w = words[idx], s = m.sc[idx], La = m.lineL[w.li] * G * labelBirth(m, idx);
      const x = m.px[idx], y = m.py[idx], fsz = m.fs * s;
      const glowA = La * (w.st === ST_ACTIVE ? 0.55 : w.st === ST_LIT ? 0.32 : 0.25) * w.act;
      if (glowA > 0.01) {
        ctx.globalAlpha = glowA;
        const gw = w.w * s * 1.7 + 30, gh = fsz * 2.4;
        ctx.drawImage(sprites.glow, x - gw / 2, y - gh / 2, gw, gh);
      }
      ctx.globalAlpha = La > 1 ? 1 : La;
      ctx.font = boldFont(fsz);
      ctx.fillStyle = w.st === ST_ACTIVE ? LABEL.active : w.st === ST_LIT ? LABEL.lit : w.st === ST_PAST ? LABEL.past : upStyle;
      ctx.fillText(w.text, x, y);
      counts.labels++;
    }

    // crimson markers: active word (word_synced) or the lit line (line_synced, independent shimmer)
    for (const idx of deferred) {
      const w = words[idx];
      const Sa = m.lineS[w.li] * G * m.wa[idx];
      let a = 0, size = c.redDot;
      if (w.st === ST_ACTIVE) { a = 1; size *= 1 + (w.popT < 0.16 && !reduced ? 0.5 * Math.sin((Math.PI * w.popT) / 0.16) : 0); }
      else if (w.st === ST_LIT) {
        const sh = 0.5 + 0.5 * Math.sin(time * w.fq2 + w.ph2);
        a = w.act * (0.45 + 0.5 * (1 - twAmp + twAmp * sh));
        size *= 0.55 + 0.1 * sh * twAmp;
      } else a = w.act * 0.6;
      if (a < 0.01) continue;
      ctx.globalAlpha = clamp01(a * Sa);
      ctx.drawImage(sprites.red, m.sx[idx] - size / 2, m.sy[idx] - size / 2, size, size);
    }
    ctx.globalAlpha = 1;
  }

  function render(pos, playing, dt) {
    const c = model?.cfg ?? cfg();
    const twAmp = reduced ? 0.12 : 0.45;
    time += dt;
    driftT += dt * (reduced ? 0 : playing ? 1 : 0.4);

    // seek detection (clock slews are ≤ 350 ms; anything > 1 s unexpected is a seek)
    if (pos != null && lastPos != null) {
      const expected = lastPos + (playing ? dt * 1000 : 0);
      if (Math.abs(pos - expected) > 1000) cam.fast = 0.8;
    }
    lastPos = pos;
    cam.fast = Math.max(0, cam.fast - dt);

    const m = model;
    let st = setState(cam.x, cam.y, 3.5, 1, -1, -1, -1, 0);
    if (m) {
      G = approach(G, 1, 3, dt);
      if (m.scatter && pos == null) { // no clock yet: nothing is "sung" → ambient sky only
        for (let i = 0; i < m.lines.length; i++) m.lineL[i] = m.lineS[i] = approach(m.lineL[i], 0, 8, dt);
        st = setState(0, 0, 2, 1, -1, -1, -1, 0);
      } else st = m.lineTimed && pos != null ? updateTimed(m, pos, dt) : updateStatic(m, dt);
    } else {
      G = 0;
    }
    ambientAmt = approach(ambientAmt, st.ambientT, st.ambientT > ambientAmt ? 1.6 : 4.5, dt);

    if (cam.snap) { cam.x = st.tx; cam.y = st.ty; cam.snap = false; }
    else {
      const f = 1 - Math.exp(-(cam.fast > 0 ? 10 : st.k) * dt);
      cam.x += (st.tx - cam.x) * f;
      cam.y += (st.ty - cam.y) * f;
    }
    const drift = driftV; // reused object (no per-frame allocation)
    drift.x = 9 * Math.sin(driftT * 0.11) + 5 * Math.sin(driftT * 0.047 + 1);
    drift.y = 6 * Math.cos(driftT * 0.083) + 3 * Math.sin(driftT * 0.031);
    const camX = cam.x + drift.x, camY = cam.y + drift.y;

    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = 'source-over';
    const fsMode = mode === 'fullscreen';
    ctx.fillStyle = fsMode ? BG_FULLSCREEN : BG;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    bg.drawSky(ctx, camX, camY, time, sprites, twAmp, fsMode ? 0.75 : 1);
    bg.drawAmbient(ctx, ambientAmt, time, drift, sprites, twAmp);
    if (m && G > 0.002) {
      const ox = W / 2 - camX, oy = H * c.anchorY - camY;
      drawConstellation(m, ox, oy, c, st.activeIdx, st.cur, pos, twAmp, st.dissolveLine ?? -1, st.dissolveT ?? 0);
    } else {
      counts.stars = counts.links = counts.labels = 0;
    }
    if (!fsMode) bg.drawVignette(ctx);
    // beat-reactive edge glow: fullscreen only (full mode has the UI's own crimson frame; mini: off)
    borderAmt = approach(borderAmt, fsMode ? 1 : 0, 4, dt);
    border.draw(ctx, dt, time, reduced, borderAmt);
  }

  let overlayText = '', overlayN = 0;
  /** Drop the backing store to 1.5× after ~1 s of frames over budget; restore after ~5 s well under. */
  function adaptResolution(ms) {
    if (power === 'performance' || reqDpr <= DPR_REDUCED) return;
    if (ms > BUDGET_MS) { slowFrames++; fastFrames = 0; } else if (ms < BUDGET_MS * 0.4) { fastFrames++; slowFrames = Math.max(0, slowFrames - 1); }
    let next = dprCap;
    if (dprCap === DPR_MAX && slowFrames > 60) next = DPR_REDUCED;
    else if (dprCap === DPR_REDUCED && fastFrames > 300) next = DPR_MAX;
    if (next !== dprCap) {
      dprCap = next; slowFrames = 0; fastFrames = 0;
      const w = W, h = H;
      if (w > 0 && h > 0) {
        DPR = Math.min(reqDpr, dprCap);
        canvas.width = Math.max(1, Math.round(W * DPR));
        canvas.height = Math.max(1, Math.round(H * DPR));
        if (sprites.dpr !== Math.min(3, DPR)) sprites = createSprites(DPR);
        bg.resize(ctx, W, H, DPR);
        border.resize(W, H, DPR);
      }
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Public interface (frozen)
  // ---------------------------------------------------------------------------------------------
  return {
    setTrack(t) {
      try {
        const next = t && typeof t === 'object' ? t : null;
        const id = next?.track_id ?? null;
        const prevId = track?.track_id ?? null;
        track = next;
        if (id !== prevId) {
          bg.setSeed(id ?? 'none');
          // never keep another song's lyrics on screen
          if (lyricsSrc && lyricsSrc.track_id !== id) { lyricsSrc = null; model = null; }
          mcache.clear();
        }
      } catch (e) { console.error('[constellation.setTrack]', e); }
    },

    setLyrics(l) {
      try {
        let src = l && typeof l === 'object' ? l : null;
        // payload for another song: ignore it (keep whatever belongs to the current track)
        if (src && track && src.track_id != null && src.track_id !== track.track_id) return;
        if (params.bench && (src || track)) src = synthBenchLyrics(src?.track_id ?? track?.track_id ?? 'bench');
        const ok = src && DISPLAYABLE.has(src.status) && Array.isArray(src.lines) && src.lines.length > 0;
        if (!ok) { lyricsSrc = null; model = null; return; }
        if (src === lyricsSrc) return;
        lyricsSrc = src;
        G = 0;
        rebuild();
      } catch (e) {
        console.error('[constellation.setLyrics]', e);
        lyricsSrc = null; model = null;
      }
    },

    frame(lyricsPosMs, playing, dtMs) {
      if (destroyed) return;
      // hidden / minimised window: draw nothing (resume is clean: dt is clamped below)
      if (typeof document !== 'undefined' && document.hidden) { frameAcc = 0; return; }
      let dt = Number(dtMs);
      if (!(dt >= 0) || dt > 250) dt = 16.7;
      // battery: ≤ 30 fps — skip frames and hand the accumulated time to the next drawn one
      if (power === 'battery') {
        frameAcc += dt;
        if (frameAcc < 31) return;
        dt = Math.min(250, frameAcc); frameAcc = 0;
      }
      const t0 = performance.now();
      try {
        if (W > 0 && H > 0) {
          // the UI applies body[data-mode] after setMode(); re-read its rects next frame, and
          // re-place words if a UI panel moved or appeared (checked once a second)
          obstacleCheckT += dt;
          if (model?.scatter && obstacleCheckT > 1000) { obstacleCheckT = 0; if (obstacleKey() !== obstaclesBuilt) pendingRebuild = true; }
          if (pendingRebuild && lyricsSrc) rebuild();
          const pos = typeof lyricsPosMs === 'number' && Number.isFinite(lyricsPosMs) ? lyricsPosMs : null;
          render(pos, !!playing, dt / 1000);
        }
      } catch (e) {
        if (errCount++ < 3) console.error('[constellation.frame]', e);
        try { ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.globalAlpha = 1; } catch { /* ignore */ }
      }
      adaptResolution(performance.now() - t0);
      if (perf && W > 0) {
        perf.record(performance.now() - t0, dt);
        try {
          if (!overlayText || (overlayN++ % 20) === 0) overlayText = `stars ${counts.stars}  links ${counts.links}  labels ${counts.labels}  dpr ${DPR}  ${power}${params.bench ? '  [bench]' : ''}${reduced ? '  [reduced]' : ''}`;
          perf.draw(ctx, W, DPR, overlayText);
        } catch { /* ignore */ }
      }
    },

    resize(cssW, cssH, dpr) {
      try {
        const w = Number(cssW), h = Number(cssH);
        reqDpr = Math.max(1, Math.min(4, Number(dpr) || 1));
        const d = Math.min(reqDpr, dprCap); // backing store capped at 2× (1.5× when over budget)
        if (!(w > 0 && h > 0)) { W = 0; H = 0; return; }
        W = w; H = h; DPR = d;
        canvas.width = Math.max(1, Math.round(W * DPR));
        canvas.height = Math.max(1, Math.round(H * DPR));
        if (sprites.dpr !== Math.min(3, DPR)) sprites = createSprites(DPR);
        bg.resize(ctx, W, H, DPR);
        border.resize(W, H, DPR);
        if (lyricsSrc && (!model || (model.scatter && (Math.abs(W - builtW) > 2 || Math.abs(H - builtH) > 2)) || Math.abs(wrapWidth() - wrapUsed) > 24 || cfg().font !== fontUsed)) rebuild();
      } catch (e) { console.error('[constellation.resize]', e); }
    },

    /** 'performance' | 'balanced' (60 fps, default) | 'battery' (≤ 30 fps). */
    setPower(p) {
      power = p === 'battery' || p === 'performance' ? p : 'balanced';
      frameAcc = 0;
    },

    pulse(p) {
      try { border.pulse(p); } catch { /* never throw */ }
    },

    setMode(m) {
      const next = m === 'mini' || m === 'fullscreen' ? m : 'full';
      if (next === mode) return;
      mode = next;
      try { rebuild(); } catch (e) { console.error('[constellation.setMode]', e); }
      pendingRebuild = true; // body[data-mode] / UI rects update after this call
    },

    destroy() {
      destroyed = true;
      if (mq?.removeEventListener) mq.removeEventListener('change', onMq);
      model = null; lyricsSrc = null; track = null;
      mcache.clear();
      try { ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.globalAlpha = 1; ctx.fillStyle = BG; ctx.fillRect(0, 0, canvas.width, canvas.height); } catch { /* ignore */ }
    },
  };
}
