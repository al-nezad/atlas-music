// Screen-filling random placement for one lyric line (v1.1 reel look): each word's star lands at a
// seeded-random spot anywhere in the safe area; the newborn label is shown large, so placement reserves
// room for its large size and keeps it fully on-screen. Coordinates are relative to the screen centre.
import { rngFor } from './rng.js';

const CANDIDATES = 12;
const EXTRA_TRIES = 40;
const PAD = 8;

// label side relative to the star: lx/ly = unit offsets (× half label size), gx/gy = fixed gap (× gap)
const SIDES = [
  { lx: 0, ly: 1, gx: 0, gy: 1 },   // below
  { lx: 0, ly: -1, gx: 0, gy: -1 }, // above
  { lx: 1, ly: 0, gx: 1, gy: 0 },   // right
  { lx: -1, ly: 0, gx: -1, gy: 0 }, // left
];

function labelBox(sx, sy, w, h, s, side, shift, gap) {
  const hw = (w * s) / 2, hh = (h * s) / 2;
  const cx = sx + side.lx * hw + side.gx * gap + (side.ly ? shift * hw : 0);
  const cy = sy + side.ly * hh + side.gy * gap;
  return { cx, cy, x1: cx - hw, y1: cy - hh, x2: cx + hw, y2: cy + hh };
}
const inside = (b, r) => b.x1 >= r.x1 && b.x2 <= r.x2 && b.y1 >= r.y1 && b.y2 <= r.y2;
const hits = (b, r, pad = 0) => b.x1 < r.x2 + pad && b.x2 > r.x1 - pad && b.y1 < r.y2 + pad && b.y2 > r.y1 - pad;

/**
 * @param items [{ text, w (px at base font), h }] in sung order
 * @param view { safe: {x1,y1,x2,y2}, avoid: [{x1,y1,x2,y2}], W, H } screen-centre coordinates
 * @param o { seed, lineId, activeScale, gap, star }
 * @returns [{ sx, sy, lx, ly, lgx, lgy }] star position + label side per item
 */
export function scatterLine(items, view, o) {
  const { safe, avoid } = view;
  const minDim = Math.min(view.W, view.H), maxDim = Math.max(view.W, view.H);
  const minJump = 0.16 * minDim, maxJump = 0.6 * maxDim;
  const big = o.activeScale * 1.06; // active label is bold
  const placed = []; // { sx, sy, box (small label), sbox (star) }
  const out = [];

  items.forEach((it, j) => {
    const r = rngFor(o.seed, 'scatter', o.lineId, j);
    const prev = placed[placed.length - 1];
    let best = null;
    for (let c = 0; c < CANDIDATES + EXTRA_TRIES; c++) {
      if (c >= CANDIDATES && best) break;
      const relaxed = c >= CANDIDATES;
      const sx = r.range(safe.x1, safe.x2), sy = r.range(safe.y1, safe.y2);
      const shift = r.range(-0.35, 0.35);
      const first = Math.floor(r() * SIDES.length);
      let side = null, bigBox = null;
      for (let k = 0; k < SIDES.length; k++) { // flip side until the large label fits on-screen
        const sd = SIDES[(first + k) % SIDES.length];
        const b = labelBox(sx, sy, it.w, it.h, big, sd, shift, o.gap);
        if (inside(b, safe) && !avoid.some((a) => hits(b, a))) { side = sd; bigBox = b; break; }
      }
      if (!side) continue;
      const starBox = { x1: sx - o.star, y1: sy - o.star, x2: sx + o.star, y2: sy + o.star };
      if (avoid.some((a) => hits(starBox, a))) continue;
      let overlap = 0, nearest = Infinity;
      for (const p of placed) {
        if (hits(bigBox, p.box, PAD) || hits(bigBox, p.sbox, PAD) || hits(starBox, p.box, PAD)) overlap++;
        nearest = Math.min(nearest, Math.hypot(sx - p.sx, sy - p.sy));
      }
      let score = placed.length ? Math.min(nearest, maxDim * 0.5) : r();
      if (prev) {
        const d = Math.hypot(sx - prev.sx, sy - prev.sy);
        if (d < minJump && !relaxed) continue;           // really jump: left/right/up/down
        if (d > maxJump) score -= (d - maxJump) * 2;     // keep links from always spanning the screen
      }
      score -= overlap * maxDim; // overlaps only as a last resort
      if (!best || score > best.score) best = { score, sx, sy, side, shift, overlap };
    }
    if (!best) { // nothing fit (tiny window / huge word): centre-ish fallback, clamped
      best = { sx: (safe.x1 + safe.x2) / 2, sy: (safe.y1 + safe.y2) / 2, side: SIDES[0], shift: 0 };
    }
    const small = labelBox(best.sx, best.sy, it.w, it.h, 1, best.side, best.shift, o.gap);
    placed.push({
      sx: best.sx, sy: best.sy, box: small,
      sbox: { x1: best.sx - o.star / 2, y1: best.sy - o.star / 2, x2: best.sx + o.star / 2, y2: best.sy + o.star / 2 },
    });
    out.push({
      sx: best.sx, sy: best.sy,
      lx: best.side.lx, ly: best.side.ly, shift: best.shift,
      lgx: best.side.gx * o.gap, lgy: best.side.gy * o.gap,
    });
  });
  return out;
}
