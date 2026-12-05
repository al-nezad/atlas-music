// FROZEN (lead). App state fed by backend events (see contracts/PROTOCOL.md).
const DEFAULT_SETTINGS = { offset_ms: 0, mode: 'full', always_on_top: false, auto_sync: true,
  power_profile: 'balanced', start_with_windows: false, check_updates: true };

export function createStore(bus) {
  const state = {
    track: null, lyrics: null, clock: null, playback: null, sync: null,
    pack: null,    // autosync.pack payload (A8)
    update: null,  // app.update payload {latest, url} (A8)
    app: { status: 'starting', message: null },
    settings: { ...DEFAULT_SETTINGS },
    error: null, connected: false, mock: false,
  };
  const subs = new Set();
  const notify = (key) => { for (const fn of subs) { try { fn(state, key); } catch (e) { console.error('[store]', e); } } };
  const set = (key, value) => { state[key] = value; notify(key); };

  const handlers = {
    'track.changed'(p) {
      const prevId = state.track?.track_id ?? null;
      const nextId = p?.track_id ?? null;
      set('track', p || null);
      if (prevId !== nextId) {
        if (state.sync) set('sync', null);
        if (state.lyrics) set('lyrics', null);
        if (state.clock) set('clock', null);
      }
    },
    'lyrics.loaded'(p) {
      if (!p || p.track_id !== state.track?.track_id) return; // stale
      set('lyrics', p);
    },
    'clock.sync'(p) {
      if (!p || p.track_id !== state.track?.track_id) return;
      if (state.clock && state.clock.track_id === p.track_id && p.seq <= state.clock.seq) return;
      set('clock', p);
    },
    'playback.state'(p) { set('playback', p || null); },
    'sync.auto'(p) { if (!p || p.track_id === state.track?.track_id) set('sync', p || null); },
    'app.state'(p) { set('app', p || { status: 'ready', message: null }); },
    'settings.changed'(p) { set('settings', { ...DEFAULT_SETTINGS, ...(p || {}) }); },
    'app.error'(p) { set('error', p || null); },
    'autosync.pack'(p) { set('pack', p || null); },
    'app.update'(p) { set('update', p || null); },
  };

  return {
    get: () => state,
    set,
    subscribe(fn) { subs.add(fn); return () => subs.delete(fn); },
    /** Apply one backend event envelope. */
    apply(name, payload) {
      if (name === 'audio.pulse') { bus.emit(name, payload); return; } // 30 Hz: no store, no notify
      const h = handlers[name];
      if (h) h(payload);
      bus.emit(name, payload);
    },
    /** Apply an app.get_state snapshot. */
    applySnapshot(s) {
      if (!s) return;
      if ('settings' in s) handlers['settings.changed'](s.settings);
      if ('app' in s) handlers['app.state'](s.app);
      if ('track' in s) handlers['track.changed'](s.track);
      if (s.lyrics) handlers['lyrics.loaded'](s.lyrics);
      if (s.playback) handlers['playback.state'](s.playback);
      if (s.sync) handlers['sync.auto'](s.sync);
      if (s.pack) handlers['autosync.pack'](s.pack);
      if (s.update) handlers['app.update'](s.update);
      if (s.clock) { state.clock = null; handlers['clock.sync'](s.clock); }
    },
  };
}
