// Atlas Music UI — pure helpers (no DOM).

export const OFFSET_STEP = 100;
export const OFFSET_COARSE = 1000; // Shift+[ / Shift+], for long video intros
export const OFFSET_MAX = 60000;

const ARTWORK_RE = /^data:image\/(?:jpeg|png);base64,[A-Za-z0-9+/]+={0,2}$/;

export function safeArtwork(a) {
  return typeof a === 'string' && a.length < 2_200_000 && ARTWORK_RE.test(a) ? a : null;
}

export function sourceLabel(s) {
  if (typeof s !== 'string' || !s.trim()) return '';
  const k = s.toLowerCase();
  if (k.includes('spotify')) return 'Spotify';
  if (k.includes('msedge')) return 'Edge';
  if (k.includes('chrome')) return 'Chrome';
  return s.replace(/\.exe$/i, '').slice(0, 40);
}

export function fmtTime(ms) {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return '0:00';
  const total = Math.floor(ms / 1000);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
}

export function fmtOffset(ms) {
  const v = Math.round(ms || 0);
  if (v === 0) return '0 ms';
  const sign = v > 0 ? '+' : '−';
  const a = Math.abs(v);
  return a >= 1000 ? `${sign}${(a / 1000).toFixed(1)} s` : `${sign}${a} ms`;
}

export function clampOffset(v) {
  return Math.max(-OFFSET_MAX, Math.min(OFFSET_MAX, Math.round(v)));
}

const CHIP = {
  word_synced: ['Word sync', 'ok'],
  line_synced: ['Line sync · words estimated', 'ok', 'This song only has line timing; word moments are estimated'],
  unsynced: ['Not synced', 'dim'],
  loading: ['Searching lyrics…', 'busy'],
  not_found: ['No lyrics found', 'dim'],
  instrumental: ['Instrumental', 'dim'],
  error: ['Lyrics error', 'err'],
};

/** Status chip for the lyrics state: {label, tone, retry}. */
export function chipFor(lyrics) {
  const status = lyrics?.status ?? 'loading';
  const [label, tone, hint = ''] = CHIP[status] || CHIP.loading;
  return { label, tone, hint, retry: status === 'error' };
}

// Friendly text for an app.error / app.state error. Never shows raw codes or traces.
const ERROR_TEXT = [
  [/LRCLIB|NETWORK|TIMEOUT|HTTP|CONNECT|OFFLINE|DNS|SSL|TLS/, 'Couldn’t reach the lyrics service. Check your connection.'],
  [/GSMTC|MEDIA|SESSION|WINRT|PLAYER/, 'Couldn’t read what’s playing right now.'],
  [/CACHE|DB|SQLITE|DISK|SETTINGS/, 'Couldn’t read local app data.'],
  [/PARSE|YAML|LRC|MALFORMED|INVALID/, 'These lyrics couldn’t be read.'],
];
const TRACE_RE = /traceback|exception|error:|\.py\b|\.js\b|line \d+|[{}<>\\]|0x[0-9a-f]+|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b/i;

export function friendlyError(err) {
  const code = typeof err?.code === 'string' ? err.code.toUpperCase() : '';
  for (const [re, text] of ERROR_TEXT) if (re.test(code)) return text;
  const msg = typeof err?.message === 'string' ? err.message.trim() : '';
  if (msg && msg.length <= 120 && !msg.includes('\n') && !TRACE_RE.test(msg)) return msg;
  return 'Something went wrong. Atlas Music will keep trying.';
}

/** Auto-sync (A5) status text for the offset panel. autoMs = slewed value from the clock. */
export function autoSyncText(enabled, sync, autoMs) {
  const st = sync?.state;
  // A9 intro gate runs with or without Auto-sync, so it is reported even when the toggle is off.
  if (st === 'waiting_vocals') return 'Auto \u00b7 waiting for vocals';
  if (st === 'provisional' && sync.reason === 'vocal_onset') return `Auto ${fmtOffset(autoMs ?? sync.offset_ms)} \u00b7 from vocals`;
  if (!enabled) return 'Auto \u00b7 off';
  if (st === 'locked') return `Auto ${fmtOffset(autoMs ?? sync.offset_ms)} \u00b7 locked`;
  if (st === 'provisional') return `Auto ${fmtOffset(autoMs ?? sync.offset_ms)} \u00b7 syncing\u2026`;
  if (st === 'measuring') return 'Auto \u00b7 measuring\u2026';
  if (st === 'unavailable') {
    return {
      pack_absent: 'Auto \u00b7 not installed',
      unsupported_gpu: 'Auto \u00b7 needs NVIDIA GPU',
      no_timing: 'Auto \u00b7 not needed (no timing)',
      disabled: 'Auto \u00b7 off',
      unverified: 'Auto \u00b7 couldn\u2019t sync this video',
    }[sync.reason] || 'Auto \u00b7 unavailable';
  }
  return 'Auto \u00b7 waiting\u2026'; // no sync.auto yet: nothing is being captured
}

export const SYNCING_HINT = 'Lining lyrics up with the singer…';
export const LISTEN_HINT = 'Listening to your PC\u2019s sound to line lyrics up with the singer. Nothing is recorded or sent.';

const CMD_ERROR_TEXT = {
  NOT_SUPPORTED: 'This player doesn’t support that',
  SESSION_NOT_FOUND: 'No active player found',
  WINDOW_OPERATION_FAILED: 'Window action failed',
};
export function commandErrorText(code) {
  return CMD_ERROR_TEXT[code] || 'Couldn’t do that right now';
}
