// STUB — Renderer agent replaces this file. Contract: contracts/PROTOCOL.md
export function createConstellation(canvas) {
  const ctx = canvas.getContext('2d');
  let lyrics = null, w = 0, h = 0, dpr = 1;
  return {
    setTrack() {}, setLyrics(l) { lyrics = l; }, setMode() {}, destroy() {},
    resize(cw, ch, d) { w = cw; h = ch; dpr = d; canvas.width = cw * d; canvas.height = ch * d; },
    frame(pos) {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.fillStyle = '#08080D'; ctx.fillRect(0, 0, w, h);
      const line = lyrics?.lines?.find((l) => l.start_ms != null && pos >= l.start_ms && pos < l.end_ms);
      ctx.fillStyle = '#FF244F'; ctx.font = '20px Segoe UI'; ctx.fillText(line?.text ?? '', 40, h / 2);
    },
  };
}
