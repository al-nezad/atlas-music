// FROZEN (lead). Interpolates the backend clock (backend owns time; this only extrapolates).
const SLEW_MS = 400;
const SNAP_THRESHOLD_MS = 350;

export function createClock(store) {
  let base = null;   // { pos, anchorPerf, rate, playing, trackId, seq }
  let slew = null;   // { err, start }
  // Auto-sync offset (backend-measured, A5), slewed so the lyric clock never jumps.
  const AUTO_SLEW_MS = 800;
  let auto = { from: 0, to: 0, start: 0 };
  const autoNow = (t) => {
    const k = Math.min(1, (t - auto.start) / AUTO_SLEW_MS);
    return auto.from + (auto.to - auto.from) * (1 - Math.pow(1 - k, 3));
  };

  function raw(t) {
    if (!base) return null;
    return base.playing ? base.pos + (t - base.anchorPerf) * base.rate : base.pos;
  }

  function media(t = performance.now()) {
    let p = raw(t);
    if (p == null) return null;
    if (slew) {
      const k = (t - slew.start) / SLEW_MS;
      if (k >= 1) slew = null; else p += slew.err * (1 - k);
    }
    const dur = store.get().track?.duration_ms;
    if (dur) p = Math.min(p, dur);
    return Math.max(0, p);
  }

  function sync(c) {
    if (!c) { base = null; slew = null; return; }
    const now = performance.now();
    const before = base && base.trackId === c.track_id ? media(now) : null;
    base = {
      pos: c.position_ms,
      anchorPerf: now - (Date.now() - c.anchor_unix_ms),
      rate: c.rate > 0 ? c.rate : 1,
      playing: c.status === 'playing',
      trackId: c.track_id,
      seq: c.seq,
    };
    const after = raw(now);
    slew = null;
    if (c.kind === 'slew' && before != null && after != null && Math.abs(before - after) <= SNAP_THRESHOLD_MS) {
      slew = { err: before - after, start: now };
    }
  }

  store.subscribe((s, key) => {
    if (key === 'sync' || key === 'settings') {
      const t = performance.now();
      const target = s.settings.auto_sync === false ? 0 : (s.sync?.offset_ms || 0);
      if (target !== auto.to) auto = { from: autoNow(t), to: target, start: t };
    }
    if (key === 'clock') sync(s.clock);
    if (key === 'track' && (!s.track || s.track.track_id !== base?.trackId)) { base = null; slew = null; }
  });

  return {
    /** Media position in ms (no user offset), or null if unknown. */
    mediaPosMs: () => media(),
    /** Position to use for lyrics: media - offset_ms (positive offset = lyrics later). */
    lyricsPosMs() {
      const m = media();
      if (m == null) return null;
      return m - (store.get().settings.offset_ms || 0) - autoNow(performance.now());
    },
    /** Current auto-sync offset in ms (A5), after slewing. */
    autoOffsetMs: () => Math.round(autoNow(performance.now())),
    get playing() { return !!base?.playing; },
  };
}
