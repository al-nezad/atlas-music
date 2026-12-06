// FROZEN (lead). Boot: store + clock + bridge, then renderer + UI, then the frame loop.
import { createBus } from './bus.js';
import { createStore } from './store.js';
import { createClock } from './clock.js';
import { createBridge } from './bridge.js';

const bus = createBus();
const store = createStore(bus);
const clock = createClock(store);
const bridge = createBridge(store);

function fatal(msg) {
  const el = document.getElementById('fatal');
  el.textContent = msg;
  el.hidden = false;
}

async function load(path, exportName) {
  try {
    const mod = await import(path);
    if (typeof mod[exportName] !== 'function') throw new Error(`${exportName} missing`);
    return mod[exportName];
  } catch (e) {
    console.error(`[main] failed to load ${path}`, e);
    fatal(`Part of the app failed to load (${path.split('/').pop()}).`);
    return null;
  }
}

async function boot() {
  const canvas = document.getElementById('stage');
  const createConstellation = await load('../renderer/constellation.js', 'createConstellation');
  const mountUI = await load('../ui/ui.js', 'mountUI');

  let renderer = null;
  try { renderer = createConstellation?.(canvas) ?? null; } catch (e) { console.error(e); fatal('Renderer failed to start.'); }
  try { mountUI?.(document.getElementById('ui'), { store, bus, send: bridge.send, clock }); } catch (e) { console.error(e); fatal('UI failed to start.'); }

  const safe = (fn) => { try { fn(); } catch (e) { console.error('[renderer]', e); } };
  // Hard rule 0: if the sync engine says this media's timing can't be verified ("unverified"), never show
  // timed lyrics at possibly wrong moments — hand the renderer an untimed (unsynced) copy instead.
  const unverified = (s) => s.sync?.state === 'unavailable' && s.sync?.reason === 'unverified';
  const lyricsForRenderer = (s) => {
    const l = s.lyrics;
    if (!l || !unverified(s) || l.status === 'unsynced' || !Array.isArray(l.lines)) return l;
    return { ...l, status: 'unsynced',
      lines: l.lines.map((ln) => ({ ...ln, start_ms: null, end_ms: null, words: [] })) };
  };
  let lastUnverified = false;
  store.subscribe((s, key) => {
    if (!renderer) return;
    if (key === 'track') safe(() => renderer.setTrack(s.track));
    if (key === 'lyrics') { lastUnverified = unverified(s); safe(() => renderer.setLyrics(lyricsForRenderer(s))); }
    if (key === 'sync' && unverified(s) !== lastUnverified) {
      lastUnverified = unverified(s);
      safe(() => renderer.setLyrics(lyricsForRenderer(s)));
    }
    if (key === 'settings') safe(() => renderer.setMode(s.settings.mode));
    if (key === 'settings' && renderer.setPower) safe(() => renderer.setPower(s.settings.power_profile || 'balanced'));
    if (key === 'settings') document.body.dataset.mode = s.settings.mode;
  });

  bus.on('audio.pulse', (p) => { if (renderer?.pulse && p) safe(() => renderer.pulse(p)); });

  const resize = () => safe(() => renderer?.resize(window.innerWidth, window.innerHeight, window.devicePixelRatio || 1));
  window.addEventListener('resize', resize);
  resize();

  let last = performance.now();
  let errors = 0;
  const loop = (t) => {
    const dt = Math.min(100, t - last);
    last = t;
    if (renderer && errors < 50) {
      // A9 intro gate: while the sync engine waits for the singer, no lyric stars at all (ambient sky only).
      const gated = store.get().sync?.state === 'waiting_vocals';
      try { renderer.frame(gated ? null : clock.lyricsPosMs(), clock.playing, dt); }
      catch (e) { if (++errors <= 3) console.error('[renderer.frame]', e); }
    }
    requestAnimationFrame(loop);
  };
  requestAnimationFrame(loop);

  // Transport: real pywebview, or mock in a normal browser.
  const params = new URLSearchParams(location.search);
  const connectReal = async () => {
    bridge.setTransport({ send: (json) => window.pywebview.api.send_command(json) });
    const res = await bridge.send('app.get_state', {});
    if (res.ok) store.applySnapshot(res.data);
  };
  if (window.pywebview?.api?.send_command) connectReal();
  else if (params.has('mock')) {
    const { startMock } = await import('./mock.js');
    startMock(bridge, store, params.get('mock') || 'word');
  } else {
    window.addEventListener('pywebviewready', connectReal, { once: true });
  }
}

boot();
