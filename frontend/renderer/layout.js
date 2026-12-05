// Deterministic constellation layout: lyrics.loaded payload -> world-space model.
// Seed = track_id + line id, so the same song always draws the same sky.
import { rngFor } from './rng.js';
import { FONT_FAMILY } from './theme.js';
import { estimateWordTimes } from './estimate.js';
import { scatterLine } from './scatter.js';

export const MAX_LINES = 1500;
export const MAX_WORDS = 6000;
const MAX_WORD_CHARS = 48;

export const LINK_SEQ = 0;
export const LINK_SEC = 1;
export const LINK_BRIDGE = 2;

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null);
const clean = (s) => String(s ?? '').replace(/\s+/g, ' ').trim();
const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);

/** Box (label + its star) for collision tests, in line-local coordinates. */
function boxOf(it) {
  const hw = it.w / 2 + 3, hh = it.h / 2 + 2;
  const sx = it.cx + it.ox * (it.w / 2) + it.ox2;
  const sy = it.cy + it.oy * (it.h / 2) + it.oy2;
  return {
    x1: Math.min(it.cx - hw, sx - 5), y1: Math.min(it.cy - hh, sy - 5),
    x2: Math.max(it.cx + hw, sx + 5), y2: Math.max(it.cy + hh, sy + 5),
  };
}
const overlaps = (a, b) => a.x1 < b.x2 && a.x2 > b.x1 && a.y1 < b.y2 && a.y2 > b.y1;

/**
 * @param lyrics lyrics.loaded payload (status word_synced | line_synced | unsynced)
 * @param opt { seed, cfg, wrapW, measure(text, font) -> px }
 */
export function buildModel(lyrics, opt) {
  const { cfg, wrapW, measure } = opt;
  const seed = String(opt.seed ?? '');
  const status = lyrics.status;
  const wordTimed = status === 'word_synced';
  let lineTimed = status === 'word_synced' || status === 'line_synced';
  let estimated = false;
  const scatter = !!opt.view && lineTimed;
  const font = `${cfg.weight} ${cfg.font}px ${FONT_FAMILY}`;
  const fs = cfg.font;
  const src = Array.isArray(lyrics.lines) ? lyrics.lines : [];

  const lines = [];
  const words = [];
  let prev = null;

  for (let k = 0; k < src.length && lines.length < MAX_LINES && words.length < MAX_WORDS; k++) {
    const L = src[k];
    if (!L || typeof L !== 'object') continue;
    const lineId = L.id ?? k;
    const lStart = num(L.start_ms), lEnd = num(L.end_ms);
    if (lineTimed && lStart == null) lineTimed = false; // missing timestamps -> static presentation

    let toks;
    if (wordTimed && Array.isArray(L.words) && L.words.length) {
      toks = L.words
        .map((w) => ({ text: clean(w?.text).slice(0, MAX_WORD_CHARS), start: num(w?.start_ms), end: num(w?.end_ms) }))
        .filter((t) => t.text);
    } else if (status === 'line_synced' && lStart != null) {
      // §A3: renderer-side estimate of word moments (payload untouched)
      toks = estimateWordTimes(L).map((t) => ({ text: t.text, start: t.start_ms, end: t.end_ms }));
      estimated = true;
    } else {
      toks = clean(L.text).split(' ').filter(Boolean).map((t) => ({ text: t.slice(0, MAX_WORD_CHARS), start: null, end: null }));
    }
    toks = toks.slice(0, MAX_WORDS - words.length);
    if (!toks.length) continue;

    const rng = rngFor(seed, 'line', lineId);

    // --- scatter layout (timed lyrics, one line on screen): stars spread over the whole screen ----
    if (scatter) {
      const items = toks.map((t) => ({ text: t.text, start: t.start, end: t.end, w: Math.max(4, measure(t.text, font)), h: fs }));
      const pos = scatterLine(items, opt.view, { seed, lineId, activeScale: cfg.activeScale, gap: cfg.labelGap, star: cfg.star });
      const w0 = words.length;
      let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
      items.forEach((it, i) => {
        const p = pos[i], next = items[i + 1];
        x1 = Math.min(x1, p.sx - it.w); x2 = Math.max(x2, p.sx + it.w);
        y1 = Math.min(y1, p.sy - it.h * 2); y2 = Math.max(y2, p.sy + it.h * 2);
        words.push({
          text: it.text, li: lines.length, row: 0,
          x: p.sx, y: p.sy, w: it.w, h: it.h,
          sx0: p.sx, sy0: p.sy, lx: p.lx, ly: p.ly, lgx: p.lgx, lgy: p.lgy, shift: p.shift, grp: p.grp, gf: 1,
          ox: 0, ox2: 0, oy: 0, oy2: 0,
          start: it.start ?? (wordTimed ? lStart : null),
          end: it.end ?? (next?.start ?? (wordTimed ? lEnd : null)),
          starScale: rng.range(0.85, 1.15),
          ph: rng.range(0, Math.PI * 2), fq: rng.range(0.7, 1.9),
          ph2: rng.range(0, Math.PI * 2), fq2: rng.range(1.3, 3.1),
          st: 0, act: 0, popT: 9, wv: 0,
        });
      });
      // sub-constellation start times (first word of each group) for the soft hand-over inside a line
      const grpStarts = [];
      pos.forEach((p, i) => { if (grpStarts[p.grp] == null) grpStarts[p.grp] = items[i].start ?? lStart ?? 0; });
      const line = { id: lineId, start: lStart, end: lEnd, cx: 0, cy: 0, hh: 0, x1, y1, x2, y2, w0, n: items.length, rows: [items.map((_, i) => w0 + i)], grpStarts };
      lines.push(line);
      prev = line;
      continue;
    }

    // --- items: measure + star placement variant ------------------------------------------
    const items = toks.map((t) => {
      const w = Math.max(4, measure(t.text, font));
      const v = rng();
      let variant, ox, ox2, oy, oy2;
      if (v < 0.42) { variant = 1; ox = rng.range(-0.75, 0.25); ox2 = 0; oy = -1; oy2 = -7; }      // star above
      else if (v < 0.8) { variant = 2; ox = rng.range(-0.35, 0.6); ox2 = 0; oy = 1; oy2 = 7; }       // star below
      else { variant = 0; ox = -1; ox2 = -8; oy = rng.range(-0.7, 0.2); oy2 = 0; }                   // star left
      return {
        text: t.text, start: t.start, end: t.end, w, h: fs,
        variant, ox, ox2, oy, oy2,
        gap: rng.range(cfg.gapMin, cfg.gapMax),
        extraL: variant === 0 ? 10 : 0,
        cx: 0, cy: 0, row: 0,
      };
    });

    // --- rows: wrap long lines into balanced rows -----------------------------------------
    let total = 0;
    items.forEach((it, i) => { total += it.w + it.extraL + (i ? it.gap : 0); });
    const nRows = total <= wrapW ? 1 : Math.max(2, Math.ceil(total / wrapW));
    const target = total / nRows;
    const rows = [[]];
    let acc = 0;
    items.forEach((it, i) => {
      let row = rows[rows.length - 1];
      let add = it.w + it.extraL + (row.length ? it.gap : 0);
      if (row.length && acc + add > target * 1.06 && rows.length < nRows) {
        rows.push([]); row = rows[rows.length - 1]; acc = 0; add = it.w + it.extraL;
      }
      row.push(i); acc += add; it.row = rows.length - 1;
    });

    // --- place: x by width + gap, y on a gentle wave with jitter ---------------------------
    const omega = (2 * Math.PI) / rng.range(360, 540);
    const phi = rng.range(0, Math.PI * 2);
    rows.forEach((row, r) => {
      let x = 0;
      row.forEach((i, j) => {
        const it = items[i];
        if (j) x += it.gap;
        x += it.extraL;
        it.cx = x + it.w / 2;
        x += it.w;
      });
      const xoff = -x / 2 + (r ? rng.range(-10, 40) : 0);
      row.forEach((i) => {
        const it = items[i];
        it.cx += xoff;
        it.cy = r * cfg.rowDy + cfg.amp * Math.sin(omega * it.cx + phi) + rng.range(-cfg.jit, cfg.jit);
      });
    });

    // --- collision pass: vertical moves only, left-to-right order preserved ----------------
    const boxes = [];
    items.forEach((it) => {
      for (let iter = 0; iter < 20; iter++) {
        const b = boxOf(it);
        let hit = null;
        for (let j = 0; j < boxes.length; j++) if (overlaps(b, boxes[j])) { hit = boxes[j]; break; }
        if (!hit) break;
        const down = hit.y2 - b.y1 + 1, up = hit.y1 - b.y2 - 1;
        it.cy += iter < 10 && Math.abs(up) < Math.abs(down) ? up : down;
      }
      boxes.push(boxOf(it));
    });

    // --- line bbox + world placement (stacked downward, meandering sideways) ---------------
    let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
    for (const b of boxes) { x1 = Math.min(x1, b.x1); y1 = Math.min(y1, b.y1); x2 = Math.max(x2, b.x2); y2 = Math.max(y2, b.y2); }
    const hh = (y2 - y1) / 2, bcx = (x1 + x2) / 2, bcy = (y1 + y2) / 2;
    let lx = 0, ly = 0;
    if (prev) {
      ly = prev.cy + Math.max(cfg.lineMin, prev.hh + hh + cfg.lineGap);
      lx = clamp(prev.cx + rng.range(-cfg.meander, cfg.meander), -cfg.meanderMax, cfg.meanderMax);
    }
    const dx = lx - bcx, dy = ly - bcy;

    const w0 = words.length;
    const rowIdx = rows.map((row) => row.map((i) => w0 + i));
    items.forEach((it, i) => {
      const next = items[i + 1];
      words.push({
        text: it.text, li: lines.length, row: it.row,
        x: it.cx + dx, y: it.cy + dy, w: it.w, h: it.h,
        ox: it.ox, ox2: it.ox2, oy: it.oy, oy2: it.oy2,
        start: it.start ?? (wordTimed ? lStart : null),
        end: it.end ?? (next?.start ?? (wordTimed ? lEnd : null)),
        starScale: rng.range(0.82, 1.18),
        ph: rng.range(0, Math.PI * 2),
        fq: rng.range(0.7, 1.9),
        ph2: rng.range(0, Math.PI * 2),
        fq2: rng.range(1.3, 3.1),
        st: 0, act: 0, popT: 9, wv: 0, grp: 0, gf: 1,
      });
    });
    const line = {
      id: lineId, start: lStart, end: lEnd,
      cx: lx, cy: ly, hh,
      x1: x1 + dx, y1: y1 + dy, x2: x2 + dx, y2: y2 + dy,
      w0, n: items.length, rows: rowIdx,
    };
    lines.push(line);
    prev = line;
  }

  // Fill missing line ends for timed lyrics (contract guarantees them; this is only defensive).
  if (lineTimed) {
    for (let i = 0; i < lines.length; i++) {
      const l = lines[i];
      if (l.end == null) l.end = i + 1 < lines.length ? lines[i + 1].start : l.start + 5000;
    }
  }

  // Star base positions (scale 1) for link building.
  const n = words.length;
  const sx0 = new Float32Array(n), sy0 = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const w = words[i];
    sx0[i] = scatter ? w.sx0 : w.x + w.ox * (w.w / 2) + w.ox2;
    sy0[i] = scatter ? w.sy0 : w.y + w.oy * (w.h / 2) + w.oy2;
  }

  // --- links ------------------------------------------------------------------------------
  const la = [], lb = [], lt = [];
  const seen = new Set();
  const add = (a, b, t) => {
    const key = a < b ? a * 8192 + b : b * 8192 + a;
    if (seen.has(key)) return false;
    seen.add(key); la.push(a); lb.push(b); lt.push(t); return true;
  };
  lines.forEach((l, i) => {
    for (let j = 1; j < l.n; j++) if (words[l.w0 + j - 1].grp === words[l.w0 + j].grp) add(l.w0 + j - 1, l.w0 + j, LINK_SEQ);
    const nx = lines[i + 1];
    if (nx && !scatter) add(l.w0 + l.n - 1, nx.w0, LINK_BRIDGE);
  });
  const deg = new Uint8Array(n);
  const maxD2 = 0; // secondary (nearest-neighbour) links removed: only the sung-order chain is drawn
  lines.forEach((l, i) => {
    const cand = [];
    const nx = cfg.secSameLineOnly ? null : lines[i + 1];
    for (let a = l.w0; a < l.w0 + l.n; a++) {
      for (let b = a + 2; b < l.w0 + l.n; b++) {
        if (words[a].row === words[b].row && b !== a + 2) continue; // long same-row chords add clutter
        const d2 = (sx0[a] - sx0[b]) ** 2 + (sy0[a] - sy0[b]) ** 2;
        if (d2 < maxD2) cand.push([d2, a, b]);
      }
      if (nx) {
        for (let b = nx.w0; b < nx.w0 + nx.n; b++) {
          const d2 = (sx0[a] - sx0[b]) ** 2 + (sy0[a] - sy0[b]) ** 2;
          if (d2 < maxD2) cand.push([d2, a, b]);
        }
      }
    }
    cand.sort((p, q) => p[0] - q[0]);
    for (const [, a, b] of cand) {
      if (deg[a] >= cfg.maxSec || deg[b] >= cfg.maxSec) continue;
      if (add(a, b, LINK_SEC)) { deg[a]++; deg[b]++; }
    }
  });

  const starts = new Float64Array(lines.length);
  // a line becomes current when its first star is born (word start for word_synced, else line start)
  lines.forEach((l, i) => {
    const w0 = words[l.w0];
    starts[i] = ((wordTimed || estimated) && w0 && w0.start != null ? w0.start : l.start) ?? 0;
  });

  return {
    // estimated line_synced words behave like word_synced in the renderer (birth + red-dot active word)
    scatter: scatter && lineTimed, cfg,
    status, wordTimed: (wordTimed || estimated) && lineTimed, estimated: estimated && lineTimed, lineTimed, font, fs,
    lines, words, starts,
    links: { a: Int32Array.from(la), b: Int32Array.from(lb), t: Uint8Array.from(lt) },
    // per-frame scratch
    px: new Float32Array(n), py: new Float32Array(n), sx: new Float32Array(n), sy: new Float32Array(n),
    sc: new Float32Array(n), vis: new Uint8Array(n),
    age: new Float32Array(n), wa: new Float32Array(n), // ms since birth; visible alpha (birth × fade)
    lineL: new Float32Array(lines.length), lineS: new Float32Array(lines.length),
    lineLT: new Float32Array(lines.length), lineST: new Float32Array(lines.length),
  };
}
