// Atlas Music UI — inline SVG icons built with DOM calls from static path data only.
const NS = 'http://www.w3.org/2000/svg';

// Each icon: list of [d, mode] where mode is 'fill' or 'stroke'.
const ICONS = {
  play: [['M8 5.5v13l10.5-6.5z', 'fill']],
  pause: [['M7 5h3.6v14H7z', 'fill'], ['M13.4 5H17v14h-3.6z', 'fill']],
  prev: [['M6 5h2.2v14H6z', 'fill'], ['M19 5.5v13L9.5 12z', 'fill']],
  next: [['M15.8 5H18v14h-2.2z', 'fill'], ['M5 5.5v13L14.5 12z', 'fill']],
  mini: [['M3.5 5.5h17v13h-17z', 'stroke'], ['M12 12h6v4.5h-6z', 'fill']],
  expand: [['M4 9.5V4h5.5', 'stroke'], ['M20 9.5V4h-5.5', 'stroke'], ['M4 14.5V20h5.5', 'stroke'], ['M20 14.5V20h-5.5', 'stroke']],
  fullscreen: [['M4 9V4h5', 'stroke'], ['M15 4h5v5', 'stroke'], ['M20 15v5h-5', 'stroke'], ['M9 20H4v-5', 'stroke']],
  exitfs: [['M9 4v5H4', 'stroke'], ['M20 9h-5V4', 'stroke'], ['M15 20v-5h5', 'stroke'], ['M4 15h5v5', 'stroke']],
  window: [['M3.5 5h17v14h-17z', 'stroke'], ['M3.5 9h17', 'stroke']],
  wave: [['M4 10.5v3', 'stroke'], ['M8 7.5v9', 'stroke'], ['M12 4.5v15', 'stroke'], ['M16 7.5v9', 'stroke'], ['M20 10.5v3', 'stroke']],
  gear: [['M12 8.6a3.4 3.4 0 1 0 0 6.8 3.4 3.4 0 0 0 0-6.8z', 'stroke'], ['M12 2.8v2.6M12 18.6v2.6M2.8 12h2.6M18.6 12h2.6M5.5 5.5l1.85 1.85M16.65 16.65l1.85 1.85M5.5 18.5l1.85-1.85M16.65 7.35l1.85-1.85', 'stroke']],
  minimize: [['M5 12.5h14', 'stroke']],
  close: [['M6.5 6.5l11 11', 'stroke'], ['M17.5 6.5l-11 11', 'stroke']],
  retry: [['M19 12a7 7 0 1 1-2.05-4.95', 'stroke'], ['M19.5 4.5v4.6h-4.6', 'stroke']],
  star: [['M12 2.5l1.9 7.6 7.6 1.9-7.6 1.9L12 21.5l-1.9-7.6L2.5 12l7.6-1.9z', 'fill']],
};

export function icon(name, size = 16) {
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  svg.classList.add('sl-icon');
  for (const [d, mode] of ICONS[name] || []) {
    const p = document.createElementNS(NS, 'path');
    p.setAttribute('d', d);
    if (mode === 'stroke') {
      p.setAttribute('fill', 'none');
      p.setAttribute('stroke', 'currentColor');
      p.setAttribute('stroke-width', '1.6');
      p.setAttribute('stroke-linecap', 'round');
      p.setAttribute('stroke-linejoin', 'round');
    } else {
      p.setAttribute('fill', 'currentColor');
    }
    svg.appendChild(p);
  }
  return svg;
}

/** Replace the icon inside a button (keeps aria-label/title on the button). */
export function setIcon(btn, name, size) {
  if (btn.dataset.icon === name) return;
  btn.dataset.icon = name;
  const old = btn.querySelector('svg.sl-icon');
  const svg = icon(name, size);
  if (old) old.replaceWith(svg); else btn.prepend(svg);
}
