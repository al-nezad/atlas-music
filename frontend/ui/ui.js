// STUB — UI agent replaces this file. Contract: contracts/PROTOCOL.md
export function mountUI(root, ctx) {
  const el = document.createElement('div');
  el.style.cssText = 'position:absolute;left:16px;top:12px;font-size:13px;opacity:.7';
  root.appendChild(el);
  ctx.store.subscribe((s) => { el.textContent = s.track ? `${s.track.artist} — ${s.track.title} · ${s.lyrics?.status ?? ''}` : (s.app.status); });
}
