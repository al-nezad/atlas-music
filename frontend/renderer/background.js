// Ambient sky: parallax dust tiles, twinkling specks, a decorative idle constellation, vignette.
import { rngFor } from './rng.js';
import { RGB, rgba } from './theme.js';

const TILE = 512; // css px

function makeTile(seed, count, dpr, crimsonShare) {
  const S = Math.round(TILE * dpr);
  const c = document.createElement('canvas');
  c.width = S; c.height = S;
  const g = c.getContext('2d');
  const r = rngFor('dust', seed);
  for (let i = 0; i < count; i++) {
    const x = r() * S, y = r() * S;
    const rad = r.range(0.35, 1.1) * dpr;
    const roll = r();
    const col = roll < crimsonShare ? RGB.crimson : roll < crimsonShare + 0.25 ? RGB.goldGlow : RGB.dustWarm;
    g.fillStyle = rgba(col, r.range(0.2, 0.75));
    g.beginPath();
    g.arc(x, y, rad, 0, Math.PI * 2);
    g.fill();
  }
  return c;
}

export function createBackground() {
  let W = 0, H = 0, DPR = 1;
  let layers = [];
  let vignette = null;
  let twinkles = [];
  let ambient = [];
  let ambientLinks = [];
  let ambP = [];

  function resize(ctx, w, h, dpr) {
    const dprChanged = dpr !== DPR || !layers.length;
    W = w; H = h; DPR = dpr;
    if (dprChanged) {
      layers = [
        { tile: makeTile('far', 140, dpr, 0.06), par: 0.05, alpha: 0.75 },
        { tile: makeTile('near', 55, dpr, 0.1), par: 0.14, alpha: 1 },
      ];
    }
    // Vignette pre-rendered at 1/4 resolution (smooth gradient, upscaled by drawImage) — no
    // per-frame full-screen gradient evaluation.
    const vw = Math.max(8, Math.ceil((W * DPR) / 4)), vh = Math.max(8, Math.ceil((H * DPR) / 4));
    vignette = document.createElement('canvas');
    vignette.width = vw; vignette.height = vh;
    const vg = vignette.getContext('2d');
    const cx = vw / 2, cy = vh / 2, rOut = Math.hypot(cx, cy);
    const grad = vg.createRadialGradient(cx, cy * 0.95, rOut * 0.35, cx, cy, rOut * 1.02);
    grad.addColorStop(0, 'rgba(0,0,0,0)');
    grad.addColorStop(0.7, 'rgba(2,2,5,0.32)');
    grad.addColorStop(1, 'rgba(2,2,5,0.72)');
    vg.fillStyle = grad;
    vg.fillRect(0, 0, vw, vh);
    const r = rngFor('twinkle');
    const count = Math.round(Math.min(60, Math.max(16, (W * H) / 16000)));
    twinkles = [];
    for (let i = 0; i < count; i++) {
      twinkles.push({ x: r() * (W + 80), y: r() * (H + 80), s: r.range(3, 7.5), a: r.range(0.3, 0.7), ph: r.range(0, 6.28), fq: r.range(0.4, 1.4), par: r.range(0.18, 0.32) });
    }
  }

  function setSeed(seed) {
    const r = rngFor('ambient', seed ?? 'none');
    ambient = [];
    let a = r.range(0, Math.PI * 2), x = r.range(-0.4, 0), y = r.range(-0.3, 0.3);
    const n = 9 + Math.floor(r() * 4);
    for (let i = 0; i < n; i++) {
      ambient.push({ x, y, s: r.range(0.7, 1.3), ph: r.range(0, 6.28), fq: r.range(0.5, 1.3) });
      a += r.range(-1.1, 1.1);
      const step = r.range(0.18, 0.34);
      x = Math.max(-0.95, Math.min(0.95, x + Math.cos(a) * step));
      y = Math.max(-0.8, Math.min(0.8, y + Math.sin(a) * step * 0.8));
    }
    // centre the figure on its bounding box
    let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
    for (const p of ambient) { x1 = Math.min(x1, p.x); y1 = Math.min(y1, p.y); x2 = Math.max(x2, p.x); y2 = Math.max(y2, p.y); }
    const mx = (x1 + x2) / 2, my = (y1 + y2) / 2, sc = 1.4 / Math.max(0.6, x2 - x1, y2 - y1);
    for (const p of ambient) { p.x = (p.x - mx) * sc; p.y = (p.y - my) * sc; }
    ambientLinks = [];
    for (let i = 1; i < n; i++) ambientLinks.push([i - 1, i]);
    for (let k = 0; k < 2; k++) {
      const i = Math.floor(r() * n), j = Math.floor(r() * n);
      if (Math.abs(i - j) > 2) ambientLinks.push([i, j]);
    }
  }
  setSeed('none');

  /** Draw in device space. camX/camY = camera world position (for parallax). */
  function drawSky(ctx, camX, camY, time, sprites, twinkleAmp, dustMul = 1) {
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    const cw = W * DPR, ch = H * DPR, tile = TILE * DPR;
    // dust tiles blitted unscaled at integer device offsets (cheapest possible path)
    const ts = Math.round(tile);
    for (const l of layers) {
      let ox = -Math.round(camX * l.par * DPR) % ts; if (ox > 0) ox -= ts;
      let oy = -Math.round(camY * l.par * DPR) % ts; if (oy > 0) oy -= ts;
      ctx.globalAlpha = l.alpha * dustMul;
      for (let x = ox; x < cw; x += ts) for (let y = oy; y < ch; y += ts) ctx.drawImage(l.tile, x, y);
    }
    // twinkling specks (screen-wrapped, with parallax)
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    const spanX = W + 80, spanY = H + 80;
    for (const t of twinkles) {
      let x = (t.x - camX * t.par) % spanX; if (x < 0) x += spanX;
      let y = (t.y - camY * t.par) % spanY; if (y < 0) y += spanY;
      const k = 0.5 + 0.5 * Math.sin(time * t.fq + t.ph);
      ctx.globalAlpha = t.a * dustMul * (1 - twinkleAmp + twinkleAmp * k);
      const s = t.s * (0.85 + 0.3 * k * twinkleAmp);
      ctx.drawImage(sprites.tiny, x - 40 - s / 2, y - 40 - s / 2, s, s);
    }
    ctx.globalAlpha = 1;
  }

  /** Decorative idle constellation (no text). amount 0..1. */
  function drawAmbient(ctx, amount, time, drift, sprites, twinkleAmp) {
    if (amount < 0.01 || !ambient.length) return;
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    // upper third: the UI's centred status message stays clear
    const R = Math.min(W, H) * 0.22;
    const cx = W / 2 + drift.x * 2, cy = H * 0.27 + drift.y * 2;
    const rot = time * 0.01;
    const cs = Math.cos(rot), sn = Math.sin(rot);
    if (ambP.length !== ambient.length) ambP = ambient.map(() => [0, 0]);
    const P = ambP; // reused point buffer
    for (let i = 0; i < ambient.length; i++) {
      const p = ambient[i];
      P[i][0] = cx + (p.x * cs - p.y * sn) * R * 1.3;
      P[i][1] = cy + (p.x * sn + p.y * cs) * R;
    }
    ctx.globalAlpha = 0.4 * amount;
    ctx.strokeStyle = 'rgba(201,165,122,0.3)';
    ctx.lineWidth = 0.6;
    ctx.beginPath();
    for (let k = 0; k < ambientLinks.length; k++) {
      const i = ambientLinks[k][0], j = ambientLinks[k][1];
      ctx.moveTo(P[i][0], P[i][1]); ctx.lineTo(P[j][0], P[j][1]);
    }
    ctx.stroke();
    for (let i = 0; i < ambient.length; i++) {
      const p = ambient[i];
      const k = 0.5 + 0.5 * Math.sin(time * p.fq + p.ph);
      ctx.globalAlpha = amount * (0.3 + 0.3 * (1 - twinkleAmp + twinkleAmp * k));
      const s = 10 * p.s * (0.9 + 0.2 * k * twinkleAmp);
      ctx.drawImage(sprites.gold, P[i][0] - s / 2, P[i][1] - s / 2, s, s);
    }
    ctx.globalAlpha = 1;
  }

  function drawVignette(ctx) {
    if (!vignette) return;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = 1;
    ctx.drawImage(vignette, 0, 0, W * DPR, H * DPR);
  }

  return { resize, setSeed, drawSky, drawAmbient, drawVignette };
}
