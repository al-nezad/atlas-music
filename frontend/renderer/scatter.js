// Scattered placement for one lyric line (reel look), but compact: each word's star lands a bounded,
// random-direction jump away from the previous star, so links stay short and the cluster wanders
// around the screen instead of ping-ponging edge to edge. Links of a group never cross when avoidable.
// Long lines are split into sub-constellations (groups) of ≤ GROUP_MAX words; each group starts fresh.
// The newborn label is shown large, so placement reserves room for its large size and keeps it on-screen.
// Coordinates are relative to the screen centre.
import { rngFor } from './rng.js';

export const GROUP_MAX = 9;
const CANDIDATES = 28;
const EXTRA_TRIES = 60;
const PAD = 8;
const JUMP_MIN = 0.12, JUMP_MAX = 0.28; // × viewport diagonal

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

/** Proper segment intersection (shared endpoints do not count). */
function crosses(ax, ay, bx, by, cx, cy, dx, dy) {
  const o = (px, py, qx, qy, rx, ry) => Math.sign((qx - px) * (ry - py) - (qy - py) * (rx - px));
  const o1 = o(ax, ay, bx, by, cx, cy), o2 = o(ax, ay, bx, by, dx, dy);
  const o3 = o(cx, cy, dx, dy, ax, ay), o4 = o(cx, cy, dx, dy, bx, by);
  return o1 * o2 < 0 && o3 * o4 < 0;
}
/** Does segment a→b pass through box r? (sampled; cheap and good enough for labels) */
function segHitsBox(ax, ay, bx, by, r) {
  for (let t = 0.15; t < 0.9; t += 0.15) {
    const x = ax + (bx - ax) * t, y = ay + (by - ay) * t;
    if (x > r.x1 && x < r.x2 && y > r.y1 && y < r.y2) return true;
  }
  return false;
}

/** Split n words into balanced groups of ≤ GROUP_MAX (16 → 8 + 8). Returns group index per word. */
export function groupWords(n) {
  const g = Math.max(1, Math.ceil(n / GROUP_MAX));
  const size = Math.ceil(n / g);
  return Array.from({ length: n }, (_, i) => Math.floor(i / size));
}

/**
 * @param items [{ text, w (px at base font), h }] in sung order
 * @param view { safe: {x1,y1,x2,y2}, avoid: [{x1,y1,x2,y2}], W, H } screen-centre coordinates
 * @param o { seed, lineId, activeScale, gap, star }
 * @returns [{ sx, sy, lx, ly, lgx, lgy, shift, grp }] star position + label side + group per item
 */
export function scatterLine(items, view, o) {
  const { safe, avoid } = view;
  const diag = Math.hypot(view.W, view.H);
  const big = o.activeScale * 1.06; // active label is bold
  const groups = groupWords(items.length);
  const out = [];
  let placed = []; // current group: { sx, sy, box (small label), sbox (star) }
  let heading = 0;

  items.forEach((it, j) => {
    const grp = groups[j];
    if (j > 0 && grp !== groups[j - 1]) placed = []; // fresh sub-constellation
    const r = rngFor(o.seed, 'scatter', o.lineId, j);
    const prev = placed[placed.length - 1];
    if (!prev) heading = r.range(0, Math.PI * 2);
    else heading += r.range(-1.1, 1.1); // slowly turning drift direction
    let best = null;

    for (let c = 0; c < CANDIDATES + EXTRA_TRIES; c++) {
      if (c >= CANDIDATES && best && best.clean) break;
      const relax = c >= CANDIDATES ? 1 + (c - CANDIDATES) / EXTRA_TRIES : 0; // 0, then 1 → 2
      let sx, sy, dirScore = 0;
      if (!prev) {
        // first star of a group: anywhere in the inner area so the cluster has room to wander
        const ix = (safe.x2 - safe.x1) * 0.2, iy = (safe.y2 - safe.y1) * 0.2;
        sx = r.range(safe.x1 + ix, safe.x2 - ix);
        sy = r.range(safe.y1 + iy, safe.y2 - iy);
      } else {
        const jmin = JUMP_MIN * diag * (relax ? 0.7 : 1);
        const jmax = JUMP_MAX * diag * (relax ? 1 + 0.5 * relax : 1);
        const ang = r.range(0, Math.PI * 2);
        const d = r.range(jmin, jmax);
        sx = prev.sx + Math.cos(ang) * d;
        sy = prev.sy + Math.sin(ang) * d;
        dirScore = Math.cos(ang - heading); // prefer continuing the drift
      }
      if (sx < safe.x1 || sx > safe.x2 || sy < safe.y1 || sy > safe.y2) continue;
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

      let overlap = 0, nearest = Infinity, crossings = 0;
      for (const p of placed) {
        if (hits(bigBox, p.box, PAD) || hits(bigBox, p.sbox, PAD) || hits(starBox, p.box, PAD)) overlap++;
        nearest = Math.min(nearest, Math.hypot(sx - p.sx, sy - p.sy));
      }
      if (prev) {
        // the new link prev→candidate must not cross earlier links of this group or run through labels
        for (let i = 1; i < placed.length - 1; i++) {
          const a = placed[i - 1], b = placed[i];
          if (crosses(prev.sx, prev.sy, sx, sy, a.sx, a.sy, b.sx, b.sy)) crossings++;
        }
        for (let i = 0; i < placed.length - 1; i++) if (segHitsBox(prev.sx, prev.sy, sx, sy, placed[i].box)) crossings++;
      }
      const spread = placed.length ? Math.min(nearest, 0.2 * diag) / (0.2 * diag) : 0;
      const score = spread + 0.6 * dirScore - 3 * crossings - 10 * overlap + 0.05 * r();
      const clean = !overlap && !crossings;
      if (!best || (clean && !best.clean) || (clean === best.clean && score > best.score)) {
        best = { score, sx, sy, side, shift, clean };
      }
    }
    if (!best) { // nothing fit (tiny window / huge word): centre fallback
      best = { sx: (safe.x1 + safe.x2) / 2, sy: (safe.y1 + safe.y2) / 2, side: SIDES[0], shift: 0 };
    }
    if (prev) heading = Math.atan2(best.sy - prev.sy, best.sx - prev.sx);
    const small = labelBox(best.sx, best.sy, it.w, it.h, 1, best.side, best.shift, o.gap);
    placed.push({
      sx: best.sx, sy: best.sy, box: small,
      sbox: { x1: best.sx - o.star / 2, y1: best.sy - o.star / 2, x2: best.sx + o.star / 2, y2: best.sy + o.star / 2 },
    });
    out.push({
      sx: best.sx, sy: best.sy, grp,
      lx: best.side.lx, ly: best.side.ly, shift: best.shift,
      lgx: best.side.gx * o.gap, lgy: best.side.gy * o.gap,
    });
  });
  return out;
}
