// Atlas Music UI layer — everything overlaid on the constellation canvas.
// Contract: contracts/PROTOCOL.md (mountUI(root, ctx)). All data text goes through textContent.
import { icon, setIcon } from './icons.js';
import { createSettingsPanel } from './settings.js';
import {
  OFFSET_STEP, OFFSET_COARSE, OFFSET_MAX, safeArtwork, sourceLabel, fmtTime, fmtOffset, clampOffset,
  chipFor, friendlyError, commandErrorText, autoSyncText, LISTEN_HINT, SYNCING_HINT,
} from './format.js';

const IDLE_FULL_MS = 3000;
const IDLE_MINI_MS = 1800;
const IDLE_FS_MS = 2000;
const TICK_MS = 250;
const USABLE = new Set(['word_synced', 'line_synced', 'unsynced']);

/* ---------- tiny DOM helpers ---------- */
function el(tag, cls, attrs) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (attrs) for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  return n;
}
function button(cls, label, iconName, size) {
  const b = el('button', `sl-btn ${cls}`, { type: 'button', 'aria-label': label, title: label });
  if (iconName) setIcon(b, iconName, size);
  return b;
}
function setText(node, text) {
  const t = text == null ? '' : String(text);
  if (node.textContent !== t) node.textContent = t;
}
function setLabel(btn, label) {
  if (btn.getAttribute('aria-label') !== label) { btn.setAttribute('aria-label', label); btn.title = label; }
}

/* ---------- view derivation (pure) ---------- */
export function deriveView(s, activeError) {
  const track = s.track;
  const status = s.app?.status;
  if (status === 'starting' && !track) return { kind: 'starting', text: 'Starting…' };
  if (status === 'error') {
    return { kind: 'error', text: friendlyError({ message: s.app?.message, ...(activeError || {}) }), retry: !!track };
  }
  if (!track) return { kind: 'nosession', text: 'Play a song in Spotify, YouTube or any player' };
  const ls = s.lyrics?.status ?? 'loading';
  if (USABLE.has(ls)) return { kind: 'lyrics' };
  if (activeError && (ls === 'loading' || ls === 'error')) {
    return { kind: 'error', text: friendlyError(activeError), retry: true, track: true };
  }
  if (ls === 'loading') return { kind: 'searching', text: 'Searching for lyrics…', track: true };
  if (ls === 'not_found') return { kind: 'notfound', text: 'No synced lyrics found for this song', track: true };
  if (ls === 'instrumental') return { kind: 'instrumental', text: 'Instrumental', track: true };
  if (ls === 'error') return { kind: 'error', text: 'Couldn’t load lyrics for this song.', retry: true, track: true };
  return { kind: 'searching', text: 'Searching for lyrics…', track: true };
}

export function mountUI(root, ctx) {
  const { store, send, clock, bus } = ctx;
  root.classList.add('sl-root');

  /* ---------- frame + drag layer ---------- */
  const frame = el('div', 'sl-frame', { 'aria-hidden': 'true' });
  const drag = el('div', 'sl-drag pywebview-drag-region', { 'aria-hidden': 'true' });

  /* ---------- top bar (full mode) ---------- */
  const topbar = el('header', 'sl-topbar sl-fadeable');
  const brand = el('div', 'sl-brand');
  const brandStar = icon('star', 11);
  const brandName = el('span', 'sl-brand-name');
  brandName.textContent = 'Atlas Music';
  brand.append(brandStar, brandName);
  const winBtns = el('div', 'sl-winbtns');
  const bMini = button('sl-win', 'Mini player (M)', 'mini', 15);
  const bGear = button('sl-win', 'Settings', 'gear', 15);
  bGear.setAttribute('aria-haspopup', 'dialog');
  const bFs = button('sl-win', 'Fullscreen (F11)', 'fullscreen', 15);
  const bMin = button('sl-win', 'Minimize', 'minimize', 15);
  const bClose = button('sl-win sl-win-close', 'Close', 'close', 15);
  winBtns.append(bGear, bFs, bMini, bMin, bClose);
  topbar.append(brand, winBtns);

  /* ---------- lyrics status chip (top-right) ---------- */
  const chip = el('div', 'sl-chip sl-fadeable', { role: 'status', 'aria-live': 'polite' });
  const chipDot = el('span', 'sl-chip-dot', { 'aria-hidden': 'true' });
  const chipLabel = el('span', 'sl-chip-label');
  const chipRetry = button('sl-chip-retry', 'Retry lyrics', 'retry', 13);
  const chipRetryText = el('span');
  chipRetryText.textContent = 'Retry';
  chipRetry.append(chipRetryText);
  chip.append(chipDot, chipLabel, chipRetry);

  /* ---------- center state message ---------- */
  const center = el('div', 'sl-center', { role: 'status', 'aria-live': 'polite' });
  const centerGlyph = icon('star', 14);
  centerGlyph.classList.add('sl-center-glyph');
  const centerText = el('div', 'sl-center-text');
  const centerSub = el('div', 'sl-center-sub');
  const centerRetry = button('sl-center-retry', 'Retry', 'retry', 14);
  const centerRetryText = el('span');
  centerRetryText.textContent = 'Retry';
  centerRetry.append(centerRetryText);
  center.append(centerGlyph, centerText, centerSub, centerRetry);

  /* ---------- player card (bottom-left) ---------- */
  const card = el('section', 'sl-card sl-fadeable', { 'aria-label': 'Now playing' });
  const art = el('div', 'sl-art');
  const artImg = el('img', 'sl-art-img', { alt: '', draggable: 'false' });
  const artFallback = el('div', 'sl-art-fallback', { 'aria-hidden': 'true' });
  artFallback.append(icon('star', 18));
  art.append(artFallback, artImg);

  const meta = el('div', 'sl-meta');
  const row1 = el('div', 'sl-row1');
  const titleEl = el('div', 'sl-title');
  const controls = el('div', 'sl-controls');
  const bPrev = button('sl-ctl', 'Previous (←)', 'prev', 14);
  const bPlay = button('sl-ctl sl-ctl-play', 'Play (Space)', 'play', 15);
  const bNext = button('sl-ctl', 'Next (→)', 'next', 14);
  controls.append(bPrev, bPlay, bNext);
  row1.append(titleEl, controls);
  const row2 = el('div', 'sl-row2');
  const artistEl = el('span', 'sl-artist');
  const sourceEl = el('span', 'sl-source');
  row2.append(artistEl, sourceEl);
  const row3 = el('div', 'sl-row3');
  const tElapsed = el('span', 'sl-time sl-time-elapsed');
  const bar = el('div', 'sl-bar', { role: 'slider', 'aria-label': 'Playback position', 'aria-valuemin': '0', 'aria-valuemax': '0', 'aria-valuenow': '0' });
  const barFill = el('div', 'sl-bar-fill');
  const barKnob = el('div', 'sl-bar-knob');
  bar.append(barFill, barKnob);
  const tTotal = el('span', 'sl-time sl-time-total');
  row3.append(tElapsed, bar, tTotal);
  meta.append(row1, row2, row3);
  card.append(art, meta);

  /* ---------- offset control (bottom-right) ---------- */
  const offset = el('section', 'sl-offset sl-fadeable', { 'aria-label': 'Lyrics timing offset' });
  const offRow = el('div', 'sl-offset-row');
  const bOffMinus = button('sl-off', 'Lyrics 100 ms earlier ([)');
  bOffMinus.append(Object.assign(el('span'), { textContent: '−100' }));
  const offValue = el('output', 'sl-offset-value', { 'aria-live': 'polite' });
  const bOffPlus = button('sl-off', 'Lyrics 100 ms later (])');
  bOffPlus.append(Object.assign(el('span'), { textContent: '+100' }));
  const bOffReset = button('sl-off sl-off-reset', 'Reset offset (\\)', 'retry', 12);
  const bOffMinus1s = button('sl-off sl-off-coarse', 'Lyrics 1 s earlier (Shift+[)');
  bOffMinus1s.append(Object.assign(el('span'), { textContent: '\u22121 s' }));
  const bOffPlus1s = button('sl-off sl-off-coarse', 'Lyrics 1 s later (Shift+])');
  bOffPlus1s.append(Object.assign(el('span'), { textContent: '+1 s' }));
  offRow.append(bOffMinus1s, bOffMinus, offValue, bOffPlus, bOffPlus1s, bOffReset);
  const offHint = el('div', 'sl-offset-hint');
  offHint.textContent = 'Lyrics timing · + = lyrics later';
  const autoRow = el('div', 'sl-auto-row');
  const bAuto = el('button', 'sl-btn sl-switch', { type: 'button', role: 'switch', 'aria-checked': 'true', 'aria-label': 'Auto-sync (A)', title: 'Auto-sync (A): line lyrics up with the singer automatically' });
  const swTrack = el('span', 'sl-switch-track', { 'aria-hidden': 'true' });
  swTrack.append(el('span', 'sl-switch-knob'));
  const swLabel = el('span', 'sl-switch-label');
  swLabel.textContent = 'Auto-sync';
  bAuto.append(swTrack, swLabel);
  const autoValue = el('span', 'sl-auto-value', { 'aria-live': 'polite' });
  const autoLink = el('button', 'sl-btn sl-auto-link', { type: 'button', title: 'Auto-sync isn\u2019t installed \u2014 open Settings to download it', 'aria-label': 'Auto-sync not installed. Open Settings to download it.' });
  autoLink.textContent = 'Auto \u00b7 not installed';
  autoLink.hidden = true;
  autoRow.append(bAuto, autoValue, autoLink);
  offset.append(offRow, autoRow, offHint);

  /* ---------- auto-sync listening indicator (under the status chip) ---------- */
  const listen = el('div', 'sl-listen sl-fadeable', { role: 'note', title: LISTEN_HINT, 'aria-label': `Auto-sync. ${LISTEN_HINT}` });
  const listenText = el('span');
  listenText.textContent = 'Auto-sync';
  listen.append(icon('wave', 12), listenText);

  /* ---------- mini bar ---------- */
  const mini = el('section', 'sl-mini', { 'aria-label': 'Mini player' });
  const miniText = el('div', 'sl-mini-text');
  const miniTitle = el('span', 'sl-mini-title');
  const miniSep = el('span', 'sl-mini-sep', { 'aria-hidden': 'true' });
  miniSep.textContent = ' — ';
  const miniArtist = el('span', 'sl-mini-artist');
  miniText.append(miniTitle, miniSep, miniArtist);
  const miniProg = el('div', 'sl-mini-prog', { 'aria-hidden': 'true' });
  const miniProgFill = el('div', 'sl-mini-prog-fill');
  miniProg.append(miniProgFill);
  const bMiniPlay = button('sl-ctl sl-ctl-play', 'Play (Space)', 'play', 15);
  const bMiniFs = button('sl-win', 'Fullscreen (F11)', 'fullscreen', 15);
  const bExpand = button('sl-win', 'Full window (M)', 'window', 15);
  mini.append(miniText, bMiniPlay, bMiniFs, bExpand, miniProg);

  /* ---------- fullscreen floating strip (shown on mouse move) ---------- */
  const fs = el('section', 'sl-fs', { 'aria-label': 'Fullscreen controls' });
  const fsText = el('div', 'sl-fs-text');
  const fsTitle = el('span', 'sl-mini-title');
  const fsSep = el('span', 'sl-mini-sep', { 'aria-hidden': 'true' });
  fsSep.textContent = ' \u2014 ';
  const fsArtist = el('span', 'sl-mini-artist');
  fsText.append(fsTitle, fsSep, fsArtist);
  const fsListen = el('span', 'sl-fs-listen', { title: LISTEN_HINT, role: 'img', 'aria-label': `Auto-sync listening. ${LISTEN_HINT}` });
  const fsPrev = button('sl-ctl', 'Previous (\u2190)', 'prev', 14);
  const fsPlay = button('sl-ctl sl-ctl-play', 'Play (Space)', 'play', 15);
  const fsNext = button('sl-ctl', 'Next (\u2192)', 'next', 14);
  const fsExit = button('sl-win sl-fs-exit', 'Exit fullscreen (Esc)', 'exitfs', 15);
  const fsDiv = el('span', 'sl-fs-div', { 'aria-hidden': 'true' });
  fs.append(fsListen, fsText, fsPrev, fsPlay, fsNext, fsDiv, fsExit);

  /* ---------- toast ---------- */
  const toast = el('div', 'sl-toast', { role: 'status', 'aria-live': 'polite' });

  /* ---------- A9 intro gate status ---------- */
  // One-time hint per track when the backend could not verify sync for this video (reason "unverified").
  const unvHint = el('div', 'sl-unv-hint', { role: 'status', 'aria-live': 'polite' });
  unvHint.textContent = 'Couldn\u2019t sync to this video \u2014 Shift+[ ] to adjust';
  let unvHintTrack = null;
  let unvHintTimer = 0;
  const vocals = el('div', 'sl-vocals', { role: 'status', 'aria-live': 'polite' });
  vocals.textContent = 'Waiting for vocals…';

  root.append(frame, drag, center, vocals, topbar, chip, listen, unvHint, card, offset, mini, fs, toast);

  /* ---------- local state ---------- */
  let dismissedError = null;     // app.error object the user/flow has moved past
  let pendingOffset = null;      // offset sent but not yet confirmed by settings.changed
  let lastMove = performance.now();
  let pointerInside = true;
  let overInteractive = false;
  let toastTimer = 0;
  let view = { kind: 'starting' };
  let windowedMode = 'full';     // last non-fullscreen mode, restored on Esc / exit
  let audioToastShown = false;

  const S = () => store.get();
  const activeError = () => {
    const e = S().error;
    return e && e !== dismissedError && e.code !== 'AUDIO_UNAVAILABLE' ? e : null;
  };

  /* ---------- commands ---------- */
  function showToast(text) {
    setText(toast, text);
    toast.classList.add('is-on');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove('is-on'), 2600);
  }
  async function cmd(name, payload = {}) {
    let res;
    try { res = await send(name, payload); } catch { res = { ok: false, error: 'INTERNAL_ERROR' }; }
    if (!res || !res.ok) showToast(commandErrorText(res?.error));
    return res;
  }

  const pb = () => S().playback;
  const isPlaying = () => (pb()?.status ? pb().status === 'playing' : clock.playing);
  const can = (k) => !!S().track && !!pb()?.[k];

  function togglePlay() { if (can('can_play_pause')) cmd('player.toggle_play_pause'); }
  function prev() { if (can('can_previous')) cmd('player.previous'); }
  function next() { if (can('can_next')) cmd('player.next'); }
  const mode = () => S().settings?.mode || 'full';
  // M: mini <-> full; from fullscreen it goes straight to mini.
  function toggleMode() { cmd('window.set_mode', { mode: mode() === 'mini' ? 'full' : 'mini' }); }
  function enterFullscreen() { if (mode() !== 'fullscreen') { windowedMode = mode(); cmd('window.set_mode', { mode: 'fullscreen' }); } }
  function exitFullscreen() { if (mode() === 'fullscreen') cmd('window.set_mode', { mode: windowedMode }); }
  function toggleFullscreen() { if (mode() === 'fullscreen') exitFullscreen(); else enterFullscreen(); }
  function setOffset(v) {
    const value = clampOffset(v);
    const cur = pendingOffset ?? (S().settings?.offset_ms || 0);
    if (value === cur) return;
    pendingOffset = value;
    renderOffset();
    cmd('settings.update', { key: 'offset_ms', value }).then((r) => {
      if (!r?.ok) { pendingOffset = null; renderOffset(); }
    });
  }
  let pendingAuto = null;
  const autoOn = () => pendingAuto ?? (S().settings?.auto_sync !== false);
  // Generic boolean/enum settings (A8) with optimistic display until settings.changed confirms.
  const pendingSet = {};
  const getSetting = (key, def) => (key in pendingSet ? pendingSet[key] : (S().settings?.[key] ?? def));
  function setSetting(key, value) {
    pendingSet[key] = value;
    settings.render();
    cmd('settings.update', { key, value }).then((r) => { if (!r?.ok) { delete pendingSet[key]; settings.render(); } });
  }
  function toggleAutoSync() {
    const value = !autoOn();
    pendingAuto = value;
    renderAuto();
    cmd('settings.update', { key: 'auto_sync', value }).then((r) => { if (!r?.ok) { pendingAuto = null; renderAuto(); } });
  }

  const settings = createSettingsPanel({
    cmd, getSetting, setSetting, autoOn,
    toggleAutoSync: () => { toggleAutoSync(); settings.render(); },
  });
  root.append(settings.el);
  bGear.addEventListener('click', () => settings.toggle());
  autoLink.addEventListener('click', () => settings.focusAutoSync());
  const syncSettingsData = (s) => { settings.setPack(s.pack); settings.setUpdate(s.update); settings.setVersion(s.app?.version); };
  syncSettingsData(S());
  const curOffset = () => pendingOffset ?? (S().settings?.offset_ms || 0);
  function retry() {
    const t = S().track;
    dismissedError = S().error;
    if (t) cmd('lyrics.retry', { track_id: t.track_id });
    render();
  }

  bMini.addEventListener('click', toggleMode);
  bExpand.addEventListener('click', () => cmd('window.set_mode', { mode: 'full' }));
  bFs.addEventListener('click', enterFullscreen);
  bMiniFs.addEventListener('click', enterFullscreen);
  fsExit.addEventListener('click', exitFullscreen);
  fsPlay.addEventListener('click', togglePlay);
  fsPrev.addEventListener('click', prev);
  fsNext.addEventListener('click', next);
  bMin.addEventListener('click', () => cmd('window.minimize'));
  bClose.addEventListener('click', () => cmd('window.close'));
  bPlay.addEventListener('click', togglePlay);
  bMiniPlay.addEventListener('click', togglePlay);
  bPrev.addEventListener('click', prev);
  bNext.addEventListener('click', next);
  bOffMinus.addEventListener('click', () => setOffset(curOffset() - OFFSET_STEP));
  bOffPlus.addEventListener('click', () => setOffset(curOffset() + OFFSET_STEP));
  bOffMinus1s.addEventListener('click', () => setOffset(curOffset() - OFFSET_COARSE));
  bOffPlus1s.addEventListener('click', () => setOffset(curOffset() + OFFSET_COARSE));
  bOffReset.addEventListener('click', () => setOffset(0));
  chipRetry.addEventListener('click', retry);
  bAuto.addEventListener('click', toggleAutoSync);
  centerRetry.addEventListener('click', retry);

  // Pointer clicks must not leave focus on a button, or the next Space re-activates it
  // instead of play/pause. Keyboard activation (detail === 0) keeps focus.
  root.addEventListener('click', (e) => {
    const b = e.target.closest?.('button');
    if (b && e.detail > 0) b.blur();
  });

  bar.addEventListener('click', (e) => {
    const dur = S().track?.duration_ms;
    if (!can('can_seek') || !dur) return;
    const r = bar.getBoundingClientRect();
    if (r.width <= 0) return;
    const f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    cmd('player.seek', { position_ms: Math.round(f * dur) });
  });

  /* ---------- keyboard ---------- */
  window.addEventListener('keydown', (e) => {
    wake();
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    if (e.key === 'F11') { e.preventDefault(); if (!e.repeat) toggleFullscreen(); return; }
    if (e.key === 'Escape' && settings.isOpen()) { e.preventDefault(); settings.close(); return; }
    if (e.key === 'Escape') { if (mode() === 'fullscreen') { e.preventDefault(); exitFullscreen(); } return; }
    const t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    const onButton = t && t.closest && t.closest('button');
    const k = e.key;
    if (k === ' ' || e.code === 'Space') {
      if (onButton) return; // native button activation handles it
      e.preventDefault();
      if (!e.repeat) togglePlay();
    } else if (k === 'ArrowLeft') { e.preventDefault(); if (!e.repeat) prev(); }
    else if (k === 'ArrowRight') { e.preventDefault(); if (!e.repeat) next(); }
    else if (e.shiftKey && (k === '{' || e.code === 'BracketLeft')) { e.preventDefault(); setOffset(curOffset() - OFFSET_COARSE); }
    else if (e.shiftKey && (k === '}' || e.code === 'BracketRight')) { e.preventDefault(); setOffset(curOffset() + OFFSET_COARSE); }
    else if (k === '[' || e.code === 'BracketLeft') { e.preventDefault(); setOffset(curOffset() - OFFSET_STEP); }
    else if (k === ']' || e.code === 'BracketRight') { e.preventDefault(); setOffset(curOffset() + OFFSET_STEP); }
    else if (k === '\\' || e.code === 'Backslash' || e.code === 'IntlBackslash') { e.preventDefault(); setOffset(0); }
    else if ((k === 'a' || k === 'A') && !e.repeat) { e.preventDefault(); toggleAutoSync(); }
    else if ((k === 'm' || k === 'M') && !e.repeat) { e.preventDefault(); toggleMode(); }
  });

  /* ---------- idle fade ---------- */
  function wake() { lastMove = performance.now(); pointerInside = true; updateIdle(); }
  window.addEventListener('mousemove', wake, { passive: true });
  window.addEventListener('mousedown', wake, { passive: true });
  window.addEventListener('wheel', wake, { passive: true });
  window.addEventListener('focusin', wake);
  document.documentElement.addEventListener('mouseleave', () => { pointerInside = false; overInteractive = false; updateIdle(); });
  root.addEventListener('mouseover', (e) => { overInteractive = !!e.target.closest?.('button, .sl-bar, .sl-card, .sl-offset, .sl-chip, .sl-settings'); });
  root.addEventListener('mouseout', (e) => { if (!e.relatedTarget || !root.contains(e.relatedTarget)) overInteractive = false; });

  function updateIdle() {
    const s = S();
    const miniMode = s.settings?.mode === 'mini';
    const quiet = performance.now() - lastMove;
    let idle;
    if (s.settings?.mode === 'fullscreen') idle = !overInteractive && (!pointerInside || quiet > IDLE_FS_MS);
    else if (miniMode) idle = !overInteractive && (!pointerInside || quiet > IDLE_MINI_MS);
    else idle = isPlaying() && !overInteractive && quiet > IDLE_FULL_MS;
    root.classList.toggle('is-idle', idle);
  }

  /* ---------- rendering ---------- */
  function renderOffset() {
    const v = curOffset();
    setText(offValue, fmtOffset(v));
    offValue.classList.toggle('is-zero', v === 0);
    bOffMinus.disabled = bOffMinus1s.disabled = v <= -OFFSET_MAX;
    bOffPlus.disabled = bOffPlus1s.disabled = v >= OFFSET_MAX;
    bOffReset.disabled = v === 0;
  }

  function renderAuto() {
    const s = S();
    const on = autoOn();
    const sync = s.sync && s.sync.track_id === s.track?.track_id ? s.sync : null;
    bAuto.setAttribute('aria-checked', on ? 'true' : 'false');
    bAuto.classList.toggle('is-on', on);
    setText(autoValue, autoSyncText(on, sync, clock.autoOffsetMs ? clock.autoOffsetMs() : sync?.offset_ms));
    const gate = sync?.state === 'waiting_vocals';
    autoValue.dataset.state = on || gate ? (sync?.state || 'waiting') : 'off';
    const notInstalled = on && sync?.state === 'unavailable' && sync.reason === 'pack_absent';
    autoLink.hidden = !notInstalled;
    autoValue.hidden = notInstalled;
    // A9: subtle "Waiting for vocals…" while the intro gate holds (CSS delays the fade-in by 1 s).
    vocals.classList.toggle('is-on', gate && !!s.track && view.kind === 'lyrics');
    if (sync?.state === 'unavailable' && sync.reason === 'unverified' && s.track && unvHintTrack !== s.track.track_id) {
      unvHintTrack = s.track.track_id;
      unvHint.classList.add('is-on');
      clearTimeout(unvHintTimer);
      unvHintTimer = setTimeout(() => unvHint.classList.remove('is-on'), 6000);
    }
    // The intro gate also listens to system audio, so the privacy indicator shows during it.
    const listening = !!s.track && ((on && ['measuring', 'provisional', 'locked'].includes(sync?.state)) || gate);
    listen.hidden = !listening;
    fsListen.hidden = !listening;
    const hint = sync?.state === 'provisional' ? SYNCING_HINT : LISTEN_HINT;
    if (listen.title !== hint) {
      listen.title = fsListen.title = hint;
      listen.setAttribute('aria-label', `Auto-sync. ${hint}`);
      fsListen.setAttribute('aria-label', `Auto-sync. ${hint}`);
    }
  }

  function renderTrack(track) {
    setText(titleEl, track?.title || 'Unknown title');
    titleEl.title = track?.title || '';
    setText(artistEl, track?.artist || 'Unknown artist');
    artistEl.title = track?.artist || '';
    const src = sourceLabel(track?.source_app);
    setText(sourceEl, src);
    sourceEl.hidden = !src;
    setText(miniTitle, track?.title || 'Unknown title');
    setText(miniArtist, track?.artist || '');
    miniSep.hidden = !track?.artist;
    setText(fsTitle, track?.title || 'Unknown title');
    setText(fsArtist, track?.artist || '');
    fsSep.hidden = !track?.artist;
    miniText.title = track ? [track.title, track.artist].filter(Boolean).join(' — ') : '';

    const artSrc = safeArtwork(track?.artwork);
    if (artSrc) {
      if (artImg.getAttribute('src') !== artSrc) artImg.src = artSrc;
      art.classList.add('has-img');
    } else {
      artImg.removeAttribute('src');
      art.classList.remove('has-img');
    }
  }

  function renderPlayback() {
    const playing = isPlaying();
    for (const b of [bPlay, bMiniPlay, fsPlay]) {
      setIcon(b, playing ? 'pause' : 'play', 15);
      setLabel(b, playing ? 'Pause (Space)' : 'Play (Space)');
      b.disabled = !can('can_play_pause');
    }
    bPrev.disabled = fsPrev.disabled = !can('can_previous');
    bNext.disabled = fsNext.disabled = !can('can_next');
    const seekable = can('can_seek') && !!S().track?.duration_ms;
    bar.classList.toggle('is-seekable', seekable);
    bar.setAttribute('aria-disabled', seekable ? 'false' : 'true');
    bar.title = seekable ? 'Seek' : '';
  }

  function renderProgress() {
    const track = S().track;
    const dur = track?.duration_ms;
    const pos = track ? clock.mediaPosMs() : null;
    setText(tElapsed, pos == null ? '–:––' : fmtTime(pos));
    const hasDur = Number.isFinite(dur) && dur > 0;
    tTotal.hidden = !hasDur;
    if (hasDur) setText(tTotal, fmtTime(dur));
    const f = hasDur && pos != null ? Math.max(0, Math.min(1, pos / dur)) : 0;
    const pct = `${(f * 100).toFixed(2)}%`;
    barFill.style.width = pct;
    barKnob.style.left = pct;
    miniProgFill.style.width = pct;
    bar.classList.toggle('is-unknown', !hasDur);
    bar.setAttribute('aria-valuemax', String(hasDur ? Math.round(dur / 1000) : 0));
    bar.setAttribute('aria-valuenow', String(pos == null ? 0 : Math.round(pos / 1000)));
    bar.setAttribute('aria-valuetext', hasDur ? `${fmtTime(pos)} of ${fmtTime(dur)}` : fmtTime(pos));
  }

  function renderChip() {
    const s = S();
    const err = activeError();
    let c = chipFor(s.lyrics);
    if (err && (!s.lyrics || s.lyrics.status === 'loading' || s.lyrics.status === 'error')) c = { label: 'Lyrics error', tone: 'err', hint: '', retry: true };
    setText(chipLabel, c.label);
    chip.title = c.hint;
    if (c.hint) chip.setAttribute('aria-label', `${c.label}. ${c.hint}`); else chip.removeAttribute('aria-label');
    chip.dataset.tone = c.tone;
    chipRetry.hidden = !c.retry;
    chip.hidden = !s.track;
  }

  function renderCenter() {
    const s = S();
    root.dataset.view = view.kind;
    center.hidden = view.kind === 'lyrics';
    center.dataset.kind = view.kind;
    setText(centerText, view.text || '');
    const t = s.track;
    const sub = view.track && t ? [t.title, t.artist].filter(Boolean).join(' — ') : '';
    setText(centerSub, sub);
    centerSub.hidden = !sub;
    centerRetry.hidden = !view.retry;
  }

  function render() {
    const s = S();
    view = deriveView(s, activeError());
    const hasTrack = !!s.track;
    card.hidden = !hasTrack;
    offset.hidden = !hasTrack;
    mini.classList.toggle('no-track', !hasTrack);
    fs.classList.toggle('no-track', !hasTrack);
    if (!hasTrack) { setText(miniTitle, ''); setText(miniArtist, ''); miniSep.hidden = true; setText(fsTitle, ''); setText(fsArtist, ''); fsSep.hidden = true; } // center message covers it
    else renderTrack(s.track);
    renderPlayback();
    renderProgress();
    renderChip();
    renderCenter();
    renderOffset();
    renderAuto();
    if (settings.isOpen()) settings.render();
    setLabel(bMini, s.settings?.mode === 'mini' ? 'Full window (M)' : 'Mini player (M)');
    updateIdle();
  }

  let lastTrackId = S().track?.track_id ?? null;
  store.subscribe((s, key) => {
    if (key === 'track') {
      const id = s.track?.track_id ?? null;
      if (id !== lastTrackId) dismissedError = s.error; // a new track starts clean
      lastTrackId = id;
    } else if (key === 'lyrics' && s.lyrics && s.lyrics.status !== 'loading' && s.lyrics.status !== 'error') {
      dismissedError = s.error; // lyrics resolved after the error
    } else if (key === 'settings') {
      pendingOffset = null;
      pendingAuto = null;
      for (const k of Object.keys(pendingSet)) delete pendingSet[k];
      if (s.settings?.mode && s.settings.mode !== 'full') settings.close();
      if (s.settings?.mode && s.settings.mode !== 'fullscreen') windowedMode = s.settings.mode;
    } else if (key === 'error' && s.error?.code === 'AUDIO_UNAVAILABLE') {
      if (!audioToastShown) { audioToastShown = true; showToast('Beat glow unavailable \u2014 couldn\u2019t access system audio'); }
    } else if (key === 'error' && s.error) {
      const ls = s.lyrics?.status;
      if (USABLE.has(ls) || ls === 'not_found' || ls === 'instrumental') showToast(friendlyError(s.error));
    }
    if (key === 'pack' || key === 'update' || key === 'app') syncSettingsData(s);
    if (key === 'pack' || key === 'update') return;
    if (key === 'clock' || key === 'connected' || key === 'mock') { renderProgress(); renderPlayback(); return; }
    render();
  });

  setInterval(() => { renderProgress(); renderPlayback(); renderAuto(); updateIdle(); }, TICK_MS);
  render();
}
