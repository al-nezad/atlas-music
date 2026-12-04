// Visual tokens for the constellation. Warm sand/gold words on near-black, crimson accents.

export const FONT_FAMILY = '"Segoe UI Variable", "Segoe UI", sans-serif';
export const BG = '#08080D';
export const CRIMSON = '#FF244F';
export const CRIMSON_GLOW = '#B00035';

// Label fill styles (alpha is part of the style; line visibility multiplies via globalAlpha).
export const LABEL = {
  upcoming: 'rgba(244, 221, 180, 0.95)', // warm gold-white
  past: 'rgba(244, 221, 180, 0.95)',     // sung words of the current line: bright warm gold-white
  active: 'rgb(255, 244, 226)',          // near-white
  lit: 'rgba(242, 216, 172, 0.96)',      // line_synced current line
  static: 'rgba(244, 221, 180, 0.95)',   // unsynced
};

export const LINK = {
  seq: 'rgba(255, 77, 109, 0.62)',       // sequential, thin bright rose
  sec: 'rgba(201, 165, 122, 0.22)',      // nearest-neighbour, faint gold
  bridge: 'rgba(255, 77, 109, 0.35)',     // last word of a line -> first of the next
  activeCore: 'rgba(255, 77, 109, 1)',
  activeGlow: 'rgba(255, 36, 79, 0.4)',
  lit: 'rgba(255, 70, 100, 0.55)',
};

// RGB triplets for sprites.
export const RGB = {
  goldCore: [255, 250, 240],
  goldGlow: [244, 196, 124],
  pastCore: [255, 244, 226],
  pastGlow: [236, 176, 112],
  crimson: [255, 36, 79],
  crimsonGlow: [176, 0, 53],
  dustWarm: [236, 220, 196],
};

export const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
