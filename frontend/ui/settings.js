// Atlas Music UI — Settings panel (PROTOCOL A8). All data text via textContent.
import { icon, setIcon } from './icons.js';

export const APP_VERSION = '1.0.0'; // fallback until app.state.version arrives
const TRACE_RE = /traceback|exception|\.py\b|line \d+|[{}<>\\]|0x[0-9a-f]+|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b/i;
const POWER = [['performance', 'Performance'], ['balanced', 'Balanced'], ['battery', 'Battery']];

function el(tag, cls, attrs, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (attrs) for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text != null) n.textContent = text;
  return n;
}
function btn(cls, label, text) {
  const b = el('button', `sl-btn ${cls}`, { type: 'button', 'aria-label': label, title: label });
  if (text != null) b.append(el('span', null, null, text));
  return b;
}
function switchBtn(label) {
  const b = el('button', 'sl-btn sl-switch', { type: 'button', role: 'switch', 'aria-checked': 'false', 'aria-label': label });
  const track = el('span', 'sl-switch-track', { 'aria-hidden': 'true' });
  track.append(el('span', 'sl-switch-knob'));
  b.append(track, el('span', 'sl-switch-label', null, label));
  return b;
}
function setSwitch(b, on) {
  b.setAttribute('aria-checked', on ? 'true' : 'false');
  b.classList.toggle('is-on', !!on);
}
const gb = (n) => (Number.isFinite(n) && n > 0 ? (n / 1e9).toFixed(n >= 1e10 ? 1 : 2) : '0');
function safeMessage(m) {
  const t = typeof m === 'string' ? m.trim() : '';
  return t && t.length <= 140 && !t.includes('\n') && !TRACE_RE.test(t) ? t : 'The download didn’t finish.';
}

/**
 * opts: { cmd(name,payload), getSetting(key, def), setSetting(key, value), autoOn(), toggleAutoSync(), onClose() }
 */
export function createSettingsPanel(opts) {
  const panel = el('section', 'sl-settings', { role: 'dialog', 'aria-modal': 'false', 'aria-labelledby': 'sl-settings-title' });
  panel.hidden = true;

  const head = el('div', 'sl-set-head');
  const title = el('h2', 'sl-set-title', { id: 'sl-settings-title' }, 'Settings');
  const bX = btn('sl-win', 'Close settings (Esc)');
  setIcon(bX, 'close', 14);
  head.append(title, bX);

  const body = el('div', 'sl-set-body');
  const section = (name) => {
    const s = el('div', 'sl-set-section');
    s.append(el('h3', 'sl-set-h', null, name));
    body.append(s);
    return s;
  };
  const row = (parent, ...kids) => { const r = el('div', 'sl-set-row'); r.append(...kids); parent.append(r); return r; };

  // Auto-sync
  const sAuto = section('Auto-sync');
  const swAuto = switchBtn('Auto-sync');
  row(sAuto, swAuto);
  const pack = el('div', 'sl-pack', { 'aria-live': 'polite' });
  const packText = el('div', 'sl-pack-text');
  const packBar = el('div', 'sl-pack-bar', { role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-label': 'Auto-sync download' });
  const packFill = el('div', 'sl-pack-fill');
  packBar.append(packFill);
  const packBytes = el('div', 'sl-pack-bytes');
  const packBtns = el('div', 'sl-pack-btns');
  const bInstall = btn('sl-set-btn sl-set-primary', 'Download Auto-sync', 'Download Auto-sync (≈3 GB, NVIDIA GPU)');
  const bCancel = btn('sl-set-btn', 'Cancel download', 'Cancel');
  const bRemove = btn('sl-set-btn', 'Remove Auto-sync pack', 'Remove');
  const bRetry = btn('sl-set-btn sl-set-primary', 'Retry download', 'Retry');
  packBtns.append(bInstall, bCancel, bRemove, bRetry);
  pack.append(packText, packBar, packBytes, packBtns);
  sAuto.append(pack);

  // Power profile
  const sPower = section('Power profile');
  const group = el('div', 'sl-seg', { role: 'radiogroup', 'aria-label': 'Power profile' });
  const powerBtns = POWER.map(([value, label]) => {
    const b = el('button', 'sl-btn sl-seg-btn', { type: 'button', role: 'radio', 'aria-checked': 'false', 'data-value': value }, label);
    b.addEventListener('click', () => opts.setSetting('power_profile', value));
    group.append(b);
    return b;
  });
  sPower.append(group);
  const powerHint = el('div', 'sl-set-hint');
  sPower.append(powerHint);

  // System
  const sSys = section('System');
  const swStart = switchBtn('Start with Windows');
  const swUpd = switchBtn('Check for updates');
  row(sSys, swStart);
  row(sSys, swUpd);
  const upd = el('div', 'sl-set-update');
  const updVersion = el('span', 'sl-set-version');
  const updAvail = btn('sl-set-avail', 'Open the release page to download the update');
  const updAvailText = el('span');
  updAvail.append(updAvailText);
  upd.append(updVersion, updAvail);
  sSys.append(upd);

  // About
  const sAbout = section('About');
  const aboutVer = el('div', 'sl-set-line');
  sAbout.append(
    aboutVer,
    el('div', 'sl-set-line', null, 'Lyrics from LRCLIB (lrclib.net), a free community lyrics database.'),
    el('div', 'sl-set-line sl-set-privacy', null, 'Auto-sync listens to your PC’s sound only to line lyrics up; nothing is recorded or sent.'),
  );

  panel.append(head, body);

  let packState = null;
  let update = null;
  let version = APP_VERSION;

  swAuto.addEventListener('click', () => opts.toggleAutoSync());
  swStart.addEventListener('click', () => opts.setSetting('start_with_windows', !opts.getSetting('start_with_windows', false)));
  swUpd.addEventListener('click', () => opts.setSetting('check_updates', !opts.getSetting('check_updates', true)));
  bInstall.addEventListener('click', () => opts.cmd('autosync.pack_install'));
  bRetry.addEventListener('click', () => opts.cmd('autosync.pack_install'));
  bCancel.addEventListener('click', () => opts.cmd('autosync.pack_cancel'));
  bRemove.addEventListener('click', () => opts.cmd('autosync.pack_remove'));
  bX.addEventListener('click', () => close());
  updAvail.addEventListener('click', () => opts.cmd('app.open_release_page'));

  function renderPack() {
    const p = packState;
    const st = p?.state ?? null;
    const busy = st === 'downloading' || st === 'installing';
    const text = {
      absent: 'Auto-sync needs a one-time download.',
      unsupported: 'Needs an NVIDIA GPU — lyrics still use database timing.',
      downloading: 'Downloading Auto-sync…',
      installing: 'Installing Auto-sync…',
      ready: 'Installed',
      error: safeMessage(p?.message),
    }[st] ?? 'Checking Auto-sync…';
    packText.textContent = text;
    pack.dataset.state = st || 'unknown';
    packBar.hidden = !busy;
    packBytes.hidden = !busy;
    if (busy) {
      const f = Math.max(0, Math.min(1, Number(p.progress) || (p.bytes_total ? p.bytes_done / p.bytes_total : 0)));
      packFill.style.width = `${(f * 100).toFixed(1)}%`;
      packBar.setAttribute('aria-valuenow', String(Math.round(f * 100)));
      packBytes.textContent = p.bytes_total ? `${gb(p.bytes_done)} / ${gb(p.bytes_total)} GB` : `${Math.round(f * 100)}%`;
    }
    bInstall.hidden = st !== 'absent';
    bCancel.hidden = !busy;
    bRemove.hidden = st !== 'ready';
    bRetry.hidden = st !== 'error';
  }

  function renderUpdate() {
    updVersion.textContent = `Version ${version}`;
    aboutVer.textContent = `Atlas Music ${version}`;
    const latest = typeof update?.latest === 'string' ? update.latest.slice(0, 32) : '';
    if (latest && latest.replace(/^v/i, '') !== version.replace(/^v/i, '')) {
      updAvailText.textContent = `Update available: ${latest} ↗`;
      updAvail.hidden = false;
    } else {
      updAvail.hidden = true;
    }
  }

  function render() {
    setSwitch(swAuto, opts.autoOn());
    setSwitch(swStart, opts.getSetting('start_with_windows', false));
    setSwitch(swUpd, opts.getSetting('check_updates', true));
    const power = opts.getSetting('power_profile', 'balanced');
    for (const b of powerBtns) {
      const on = b.dataset.value === power;
      b.setAttribute('aria-checked', on ? 'true' : 'false');
      b.classList.toggle('is-on', on);
      b.tabIndex = on ? 0 : -1;
    }
    powerHint.textContent = {
      performance: 'Smoothest animation; keeps Auto-sync ready longer.',
      balanced: 'Smooth animation with sensible background use.',
      battery: '30 fps, no beat glow, Auto-sync only until lyrics lock.',
    }[power] || '';
    renderPack();
    renderUpdate();
  }

  // Arrow keys move within the power radio group.
  group.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    e.stopPropagation();
    const i = powerBtns.findIndex((b) => b.classList.contains('is-on'));
    const n = powerBtns[(i + (e.key === 'ArrowRight' ? 1 : powerBtns.length - 1)) % powerBtns.length];
    opts.setSetting('power_profile', n.dataset.value);
    n.focus();
  });

  let returnFocus = null;
  function open() {
    if (!panel.hidden) return;
    returnFocus = document.activeElement;
    panel.hidden = false;
    render();
    (panel.querySelector('.sl-switch') || bX).focus({ preventScroll: true });
  }
  function close() {
    if (panel.hidden) return;
    panel.hidden = true;
    if (returnFocus && document.contains(returnFocus)) returnFocus.focus({ preventScroll: true });
    opts.onClose?.();
  }

  return {
    el: panel,
    open, close, render,
    toggle() { if (panel.hidden) open(); else close(); },
    isOpen: () => !panel.hidden,
    /** Open on the Auto-sync section (e.g. from "Auto · not installed"). */
    focusAutoSync() {
      open();
      sAuto.scrollIntoView({ block: 'nearest' });
      const target = [bInstall, bRetry, bCancel, bRemove].find((b) => !b.hidden) || swAuto;
      target.focus({ preventScroll: true });
    },
    setPack(p) { packState = p && typeof p === 'object' ? p : null; renderPack(); },
    setUpdate(u) {
      update = u && typeof u === 'object' ? u : null;
      renderUpdate();
    },
    setVersion(v) {
      const next = typeof v === 'string' && /^v?\d+(\.\d+){0,3}([-+][\w.]{1,20})?$/.test(v) ? v.replace(/^v/i, '') : APP_VERSION;
      if (next !== version) { version = next; renderUpdate(); }
    },
  };
}
