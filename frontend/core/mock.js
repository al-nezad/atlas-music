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
  let settings = { offset_ms: 0, mode: 'full', always_on_top: false };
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
      if (p.key === 'offset_ms' && Number.isInteger(p.value) && Math.abs(p.value) <= 2000) settings = { ...settings, offset_ms: p.value };
      else if (p.key === 'always_on_top' && typeof p.value === 'boolean') settings = { ...settings, always_on_top: p.value };
      else throw 'INVALID_ARGUMENT';
      emit('settings.changed', settings);
    },
    'window.set_mode': (p) => {
      if (p.mode !== 'full' && p.mode !== 'mini') throw 'INVALID_ARGUMENT';
      settings = { ...settings, mode: p.mode, always_on_top: p.mode === 'mini' ? true : settings.always_on_top };
      emit('settings.changed', settings);
    },
    'window.minimize': () => {},
    'window.close': () => {},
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
  emit('settings.changed', settings);
  emit('app.state', { status: track ? 'ready' : 'no_session', message: null });
  emit('track.changed', track);
  if (track) {
    emit('playback.state', playback());
    emit('clock.sync', clock());
    emit('lyrics.loaded', { track_id: track.track_id, status: 'loading', source: 'lrclib', match: null, lines: [] });
    if (lyrics.status !== 'loading') setTimeout(() => emit('lyrics.loaded', lyrics), 700);
    setInterval(() => emit('clock.sync', clock('slew')), 2000);
  }
}
