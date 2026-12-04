// Beat-reactive inner screen-edge glow (fullscreen mode). Driven by audio.pulse payloads.
// Safety: brightness change rate is capped; reduced motion → steady glow; no pulses for >1 s → slow breathing.

const STALE_MS = 1000;
const MAX_RATE = 5; // max intensity change per second (full 0→1 swing takes ≥ 200 ms)

export function createBorder() {
  let W = 0, H = 0, DPR = 1;
  let glow = null;
  let level = 0, bass = 0, lastPulse = -1e9, flash = 0, smooth = 0.35, shown = 0;

  function resize(w, h, dpr) {
    W = w; H = h; DPR = dpr;
    // pre-rendered at half resolution; the frame is drawn with one scaled blit per frame
    const cw = Math.max(16, Math.round((W * DPR) / 2)), ch = Math.max(16, Math.round((H * DPR) / 2));
    glow = document.createElement('canvas');
    glow.width = cw; glow.height = ch;
    const g = glow.getContext('2d');
    const band = (th, inner, outer) => {
      const strip = (x0, y0, x1, y1, rx, ry, rw, rh) => {
        const gr = g.createLinearGradient(x0, y0, x1, y1);
        gr.addColorStop(0, inner);
        gr.addColorStop(0.35, outer);
        gr.addColorStop(1, 'rgba(176,0,53,0)');
        g.fillStyle = gr;
        g.fillRect(rx, ry, rw, rh);
      };
      strip(0, 0, 0, th, 0, 0, cw, th);                 // top
      strip(0, ch, 0, ch - th, 0, ch - th, cw, th);     // bottom
      strip(0, 0, th, 0, 0, 0, th, ch);                 // left
      strip(cw, 0, cw - th, 0, cw - th, 0, th, ch);     // right
    };
    const base = Math.min(cw, ch);
    g.globalCompositeOperation = 'lighter';
    band(base * 0.16, 'rgba(176,0,53,0.55)', 'rgba(176,0,53,0.18)');  // wide soft bloom
    band(base * 0.035, 'rgba(255,36,79,0.9)', 'rgba(255,36,79,0.25)'); // tight bright rim
  }

  function pulse(p) {
    if (!p || typeof p !== 'object') return;
    const n = (v) => (typeof v === 'number' && Number.isFinite(v) ? Math.max(0, Math.min(1, v)) : 0);
    level = n(p.level);
    bass = n(p.bass);
    lastPulse = performance.now();
    if (p.beat === true) flash = Math.max(flash, 0.35 + 0.65 * (typeof p.strength === 'number' ? n(p.strength) : 0.7));
  }

  /** amount: 0 = off, 1 = full strength (fades with mode changes). */
  function draw(ctx, dt, time, reduced, amount) {
    if (!glow) return;
    let target;
    if (reduced) {
      target = 0.42;
      flash = 0;
    } else if (performance.now() - lastPulse > STALE_MS) {
      target = 0.34 + 0.12 * Math.sin((time * 2 * Math.PI) / 4.5); // slow breathing
      flash *= Math.exp(-dt * 12);
    } else {
      smooth += (0.65 * bass + 0.35 * level - smooth) * (1 - Math.exp(-dt * 10));
      target = 0.22 + 0.45 * smooth + 0.55 * flash;
      flash *= Math.exp(-dt * 12); // ~250 ms decay
    }
    target = Math.min(1, target) * amount;
    const step = MAX_RATE * dt;
    shown += Math.max(-step, Math.min(step, target - shown));
    if (shown < 0.005) return;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = Math.min(1, shown);
    ctx.drawImage(glow, 0, 0, W * DPR, H * DPR);
    ctx.globalAlpha = 1;
  }

  return { resize, pulse, draw };
}
