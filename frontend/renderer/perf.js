// Debug helpers: ?fps=1 frame-time overlay, ?bench=1 synthetic 500-word lyrics.

const N = 240;

export function createPerf() {
  const cpu = new Float32Array(N);
  const gap = new Float32Array(N);
  let i = 0, filled = 0, frames = 0;
  let stats = { cpuP50: 0, cpuP95: 0, dtP50: 0, dtP95: 0, fps: 0 };
  const pct = (arr, n, p) => {
    const s = Array.from(arr.subarray(0, n)).sort((a, b) => a - b);
    return s[Math.min(n - 1, Math.floor(p * (n - 1)))] || 0;
  };
  return {
    record(cpuMs, dtMs) {
      cpu[i] = cpuMs; gap[i] = dtMs; i = (i + 1) % N; filled = Math.min(N, filled + 1);
      if (++frames % 20 === 0 && filled > 10) {
        const dt50 = pct(gap, filled, 0.5);
        stats = { cpuP50: pct(cpu, filled, 0.5), cpuP95: pct(cpu, filled, 0.95), dtP50: dt50, dtP95: pct(gap, filled, 0.95), fps: dt50 > 0 ? 1000 / dt50 : 0 };
      }
    },
    get stats() { return stats; },
    draw(ctx, W, dpr, extra) {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.globalAlpha = 1;
      const lines = [
        `frame() cpu  p50 ${stats.cpuP50.toFixed(2)}  p95 ${stats.cpuP95.toFixed(2)} ms`,
        `rAF interval p50 ${stats.dtP50.toFixed(1)}  p95 ${stats.dtP95.toFixed(1)} ms  (~${stats.fps.toFixed(0)} fps)`,
        extra,
      ];
      ctx.font = '11px Consolas, "Cascadia Mono", monospace';
      ctx.textAlign = 'right';
      ctx.textBaseline = 'top';
      // top-centre, below the UI top bar (status chip lives top-right)
      const x = W / 2 + 168, y0 = 52;
      ctx.fillStyle = 'rgba(8,8,13,0.72)';
      ctx.fillRect(x - 342, y0 - 6, 348, lines.length * 15 + 10);
      ctx.fillStyle = 'rgba(255, 200, 170, 0.92)';
      lines.forEach((l, k) => ctx.fillText(l, x, y0 + k * 15));
    },
  };
}

const VOCAB = ('star light echo river night signal silver comet orbit ember velvet dream window ' +
  'shadow ocean gravity radio static paper midnight crystal heart wander follow burning glow ' +
  'falling city northern quiet thunder golden horizon').split(' ');

/** 50 lines × 10 words = 500 words, word_synced. Benchmark only (?bench=1). */
export function synthBenchLyrics(trackId) {
  const lines = [];
  let seed = 7;
  const rnd = () => ((seed = (seed * 16807) % 2147483647) / 2147483647);
  for (let l = 0; l < 50; l++) {
    const start = 1000 + l * 1500;
    const words = [];
    for (let w = 0; w < 10; w++) {
      const s = start + w * 150;
      words.push({ id: w, text: VOCAB[Math.floor(rnd() * VOCAB.length)], start_ms: s, end_ms: s + 150 });
    }
    lines.push({ id: l, text: words.map((w) => w.text).join(' '), start_ms: start, end_ms: start + 1500, words });
  }
  return { track_id: trackId, status: 'word_synced', source: 'bench', match: null, lines };
}
