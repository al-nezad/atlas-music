// FROZEN (lead). Fake backend for browser dev: ?mock=word|line|unsynced|none|nosession|instrumental|loading
// Optional: &t=<start seconds>  &paused=1
import { envelope } from './bridge.js';

const fx = (name) => fetch(new URL(`../../contracts/fixtures/${name}.json`, import.meta.url)).then((r) => r.json());

export async function startMock(bridge, store, kind) {
  store.set('mock', true);
  const params = new URLSearchParams(location.search);
  const startMs = Math.round(parseFloat(params.get('t') || '0') * 1000);
  let playing = params.get('paused') !== '1';
  let seq = 0;
  let pos = startMs;
  let anchor = Date.now();
  let settings = { offset_ms: 0, mode: 'full', always_on_top: false, auto_sync: true };
  let prevMode = 'full';
  let packTimer = null;
  // Synthetic 120 BPM audio pulses while in fullscreen (real app: WASAPI loopback in Python).
  let pulseTimer = null, pulseSeq = 0;
  const setPulses = (on) => {
    if (on && !pulseTimer) {
      const t0 = performance.now();
      pulseTimer = setInterval(() => {
        const t = (performance.now() - t0) / 1000, ph = (t * 2) % 1; // 2 beats/s
        const env = Math.exp(-ph * 6);
        emit('audio.pulse', { level: 0.35 + 0.3 * env, bass: env, beat: ph < 1 / 30 * 2, strength: 0.8, seq: ++pulseSeq });
      }, 33);
    } else if (!on && pulseTimer) { clearInterval(pulseTimer); pulseTimer = null; }
  };
  const track = kind === 'nosession' ? null : await fx('track');
  let lyrics = null;
  if (track) {
    const file = { word: 'lyrics_word', line: 'lyrics_line', unsynced: 'lyrics_unsynced' }[kind];
    lyrics = file ? await fx(file) : { track_id: track.track_id, status: kind === 'none' ? 'not_found' : kind, source: 'lrclib', match: null, lines: [] };
  }

  const emit = (name, payload) => bridge.receive(envelope('event', name, payload));
  const curPos = () => (playing ? pos + (Date.now() - anchor) : pos);
  const clock = (kind2 = 'snap') => {
    if (!track) return null;
    return { track_id: track.track_id, position_ms: curPos(), anchor_unix_ms: Date.now(), rate: 1, status: playing ? 'playing' : 'paused', seq: ++seq, kind: kind2 };
  };
  const playback = () => track ? { track_id: track.track_id, status: playing ? 'playing' : 'paused', can_play_pause: true, can_next: true, can_previous: true, can_seek: true } : null;
  const reanchor = () => { pos = curPos(); anchor = Date.now(); };

  const handlers = {
    'app.get_state': () => ({ track, lyrics: lyrics && lyrics.status !== 'loading' ? lyrics : null, clock: clock(), playback: playback(), app: { status: track ? 'ready' : 'no_session', message: null }, settings }),
    'player.toggle_play_pause': () => { reanchor(); playing = !playing; emit('playback.state', playback()); emit('clock.sync', clock()); },
    'player.next': () => { reanchor(); pos = 0; emit('clock.sync', clock()); },
    'player.previous': () => { reanchor(); pos = 0; emit('clock.sync', clock()); },
    'player.seek': (p) => { if (!Number.isFinite(p.position_ms)) throw 'INVALID_ARGUMENT'; pos = Math.max(0, p.position_ms); anchor = Date.now(); emit('clock.sync', clock()); },
    'lyrics.retry': () => {},
    'settings.update': (p) => {
      if (p.key === 'offset_ms' && Number.isInteger(p.value) && Math.abs(p.value) <= 60000) settings = { ...settings, offset_ms: p.value };
      else if (p.key === 'always_on_top' && typeof p.value === 'boolean') settings = { ...settings, always_on_top: p.value };
      else if (p.key === 'auto_sync' && typeof p.value === 'boolean') settings = { ...settings, auto_sync: p.value };
      else if (p.key === 'power_profile' && ['performance', 'balanced', 'battery'].includes(p.value)) settings = { ...settings, power_profile: p.value };
      else if ((p.key === 'start_with_windows' || p.key === 'check_updates') && typeof p.value === 'boolean') settings = { ...settings, [p.key]: p.value };
      else throw 'INVALID_ARGUMENT';
      emit('settings.changed', settings);
    },
    'window.set_mode': (p) => {
      if (!['full', 'mini', 'fullscreen'].includes(p.mode)) throw 'INVALID_ARGUMENT';
      if (p.mode === 'fullscreen' && settings.mode !== 'fullscreen') prevMode = settings.mode;
      settings = { ...settings, mode: p.mode, always_on_top: p.mode === 'mini' ? true : settings.always_on_top };
      emit('settings.changed', settings);
      setPulses(p.mode === 'fullscreen');
    },
    'window.minimize': () => {},
    'window.close': () => {},
    // A8: simulated Auto-sync pack download (~3 GB over ~8 s) and release page.
    'autosync.pack_install': () => {
      const total = 3.0e9; let done = 0;
      clearInterval(packTimer);
      packTimer = setInterval(() => {
        done = Math.min(total, done + total / 40);
        const state = done < total ? 'downloading' : 'ready';
        emit('autosync.pack', { state, progress: done / total, bytes_done: Math.round(done), bytes_total: total, message: null });
        if (state === 'ready') clearInterval(packTimer);
      }, 200);
    },
    'autosync.pack_cancel': () => { clearInterval(packTimer); emit('autosync.pack', { state: 'absent', progress: 0, bytes_done: 0, bytes_total: 0, message: null }); },
    'autosync.pack_remove': () => emit('autosync.pack', { state: 'absent', progress: 0, bytes_done: 0, bytes_total: 0, message: null }),
    'app.open_release_page': () => {},
  };

  bridge.setTransport({
    async send(json) {
      const env = JSON.parse(json);
      let res;
      try {
        const h = handlers[env.name];
        if (!h) res = { ok: false, error: 'UNKNOWN_COMMAND', data: null };
        else res = { ok: true, error: null, data: h(env.payload || {}) ?? null };
      } catch (e) {
        res = { ok: false, error: typeof e === 'string' ? e : 'INTERNAL_ERROR', data: null };
      }
      return JSON.stringify(envelope('response', env.name, res, env.request_id));
    },
  });

  // Simulate backend start-up: state first, lyrics arrive a bit later, heartbeats every 2 s.
  if (params.get('mode') === 'fullscreen') { settings = { ...settings, mode: 'fullscreen' }; setPulses(true); }
  emit('settings.changed', settings);
  emit('app.state', { status: track ? 'ready' : 'no_session', message: null, version: '1.0.0' });
  emit('autosync.pack', { state: 'absent', progress: 0, bytes_done: 0, bytes_total: 0, message: null });
  emit('track.changed', track);
  if (track) {
    emit('playback.state', playback());
    emit('clock.sync', clock());
    emit('lyrics.loaded', { track_id: track.track_id, status: 'loading', source: 'lrclib', match: null, lines: [] });
    if (lyrics.status !== 'loading') setTimeout(() => emit('lyrics.loaded', lyrics), 700);
    setInterval(() => emit('clock.sync', clock('slew')), 2000);
    if (params.get('unverified') === '1') {
      // Hard rule 0 demo: engine can't verify this media's timing -> untimed display.
      emit('sync.auto', { track_id: track.track_id, offset_ms: 0, confidence: 0, lines: 0, state: 'measuring' });
      setTimeout(() => emit('sync.auto', { track_id: track.track_id, offset_ms: 0, confidence: 0, lines: 0, state: 'unavailable', reason: 'unverified' }), 3000);
    } else if (params.get('intro') === '1') {
      // A9 intro gate demo: wait for vocals 6 s, then a provisional offset from the detected vocal onset.
      const first = lyrics.lines?.[0]?.start_ms ?? 0;
      emit('sync.auto', { track_id: track.track_id, offset_ms: 0, confidence: 0, lines: 0, state: 'waiting_vocals', gate: { lrc_first_ms: first, window_end_ms: first + 30000 } });
      setTimeout(() => emit('sync.auto', { track_id: track.track_id, offset_ms: 2000, confidence: 0.5, lines: 0, state: 'provisional', reason: 'vocal_onset' }), 6000);
    } else {
      // Simulated auto-sync: measuring, then locked at +180 ms.
      emit('sync.auto', { track_id: track.track_id, offset_ms: 0, confidence: 0, lines: 0, state: 'measuring' });
      setTimeout(() => emit('sync.auto', { track_id: track.track_id, offset_ms: 180, confidence: 0.8, lines: 6, state: 'locked' }), 6000);
    }
  }
}
