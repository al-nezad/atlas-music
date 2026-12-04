// Pre-rendered glow sprites (offscreen canvases). No per-frame shadowBlur anywhere.
import { RGB, rgba } from './theme.js';

function makeCanvas(w, h) {
  const c = document.createElement('canvas'); // never attached to the DOM
  c.width = Math.max(1, Math.round(w));
  c.height = Math.max(1, Math.round(h));
  return c;
}

/** 4-point sparkle with a soft halo. `S` is the sprite size in device px. */
function sparkle(S, core, glow, { halo = 0.75, waist = 0.055, spike = 0.46, dot = 0.1 } = {}) {
  const c = makeCanvas(S, S), g = c.getContext('2d');
  const m = S / 2;
  const rg = g.createRadialGradient(m, m, 0, m, m, m);
  rg.addColorStop(0, rgba(glow, halo));
  rg.addColorStop(0.12, rgba(glow, halo * 0.6));  // tight bright bloom
  rg.addColorStop(0.3, rgba(glow, halo * 0.22));
  rg.addColorStop(0.6, rgba(glow, halo * 0.05));
  rg.addColorStop(1, rgba(glow, 0));
  g.fillStyle = rg;
  g.fillRect(0, 0, S, S);
  const L = S * spike, wd = S * waist;
  g.beginPath();
  g.moveTo(m, m - L);
  g.quadraticCurveTo(m + wd, m - wd, m + L, m);
  g.quadraticCurveTo(m + wd, m + wd, m, m + L);
  g.quadraticCurveTo(m - wd, m + wd, m - L, m);
  g.quadraticCurveTo(m - wd, m - wd, m, m - L);
  g.closePath();
  g.fillStyle = rgba(core, 1);
  g.fill();
  g.beginPath();
  g.arc(m, m, Math.max(0.6, S * dot), 0, Math.PI * 2);
  g.fillStyle = 'rgba(255, 252, 244, 1)';
  g.fill();
  return c;
}

/** Crimson "active" marker: hot core, short diamond glint, wide crimson bloom. */
function redDot(S) {
  const c = makeCanvas(S, S), g = c.getContext('2d');
  const m = S / 2;
  const rg = g.createRadialGradient(m, m, 0, m, m, m);
  rg.addColorStop(0, rgba(RGB.crimsonGlow, 0.85));
  rg.addColorStop(0.18, rgba(RGB.crimsonGlow, 0.55));
  rg.addColorStop(0.45, rgba(RGB.crimsonGlow, 0.16));
  rg.addColorStop(1, rgba(RGB.crimsonGlow, 0));
  g.fillStyle = rg;
  g.fillRect(0, 0, S, S);
  const L = S * 0.2, wd = S * 0.05;
  g.beginPath();
  g.moveTo(m, m - L);
  g.quadraticCurveTo(m + wd, m - wd, m + L, m);
  g.quadraticCurveTo(m + wd, m + wd, m, m + L);
  g.quadraticCurveTo(m - wd, m + wd, m - L, m);
  g.quadraticCurveTo(m - wd, m - wd, m, m - L);
  g.closePath();
  g.fillStyle = rgba(RGB.crimson, 1);
  g.fill();
  g.beginPath();
  g.arc(m, m, S * 0.075, 0, Math.PI * 2);
  g.fillStyle = rgba(RGB.crimson, 1);
  g.fill();
  g.beginPath();
  g.arc(m, m, S * 0.03, 0, Math.PI * 2);
  g.fillStyle = 'rgba(255, 214, 222, 0.95)';
  g.fill();
  return c;
}

/** Soft elliptical warm glow placed behind the active label. */
function labelGlow(S) {
  const c = makeCanvas(S * 2, S), g = c.getContext('2d');
  g.setTransform(2, 0, 0, 1, 0, 0);
  const m = S / 2;
  const rg = g.createRadialGradient(m, m, 0, m, m, m);
  rg.addColorStop(0, 'rgba(236, 184, 120, 0.55)');
  rg.addColorStop(0.45, 'rgba(200, 120, 90, 0.18)');
  rg.addColorStop(1, 'rgba(176, 0, 53, 0)');
  g.fillStyle = rg;
  g.fillRect(0, 0, S, S);
  return c;
}

/** Big faint crimson nebula behind the current line. */
function nebula(S) {
  const c = makeCanvas(S, S), g = c.getContext('2d');
  const m = S / 2;
  const rg = g.createRadialGradient(m, m, 0, m, m, m);
  rg.addColorStop(0, 'rgba(176, 0, 53, 0.55)');
  rg.addColorStop(0.4, 'rgba(120, 0, 40, 0.22)');
  rg.addColorStop(1, 'rgba(60, 0, 20, 0)');
  g.fillStyle = rg;
  g.fillRect(0, 0, S, S);
  return c;
}

export function createSprites(dpr = 1) {
  const d = Math.max(1, Math.min(3, dpr));
  return {
    dpr: d,
    // star sprite is drawn at ~10–20 css px; keep source ≈ 2× device size for clean downsampling
    gold: sparkle(Math.round(40 * d), RGB.goldCore, RGB.goldGlow),
    past: sparkle(Math.round(40 * d), RGB.pastCore, RGB.pastGlow, { halo: 0.55 }),
    tiny: sparkle(Math.round(16 * d), RGB.dustWarm, RGB.goldGlow, { halo: 0.3, waist: 0.07, dot: 0.07 }),
    red: redDot(Math.round(64 * d)),
    glow: labelGlow(Math.round(64 * d)),
    nebula: nebula(256),
  };
}
