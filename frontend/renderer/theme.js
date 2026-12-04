// Visual tokens for the constellation. Warm sand/gold words on near-black, crimson accents.

export const FONT_FAMILY = '"Segoe UI Variable", "Segoe UI", sans-serif';
export const BG = '#08080D';
export const CRIMSON = '#FF244F';
export const CRIMSON_GLOW = '#B00035';

// Label fill styles (alpha is part of the style; line visibility multiplies via globalAlpha).
export const LABEL = {
  upcoming: 'rgba(226, 196, 152, 0.92)', // sand
  past: 'rgba(222, 186, 146, 0.76)',     // sung words of the current line: still clearly visible
  active: 'rgb(255, 238, 208)',          // bright gold-cream
  lit: 'rgba(242, 216, 172, 0.96)',      // line_synced current line
  static: 'rgba(226, 196, 152, 0.9)',    // unsynced
};

export const LINK = {
  seq: 'rgba(206, 74, 98, 0.50)',        // sequential, thin crimson-rose
  sec: 'rgba(201, 165, 122, 0.22)',      // nearest-neighbour, faint gold
  bridge: 'rgba(206, 74, 98, 0.22)',     // last word of a line -> first of the next
  activeCore: 'rgba(255, 36, 79, 0.95)',
  activeGlow: 'rgba(176, 0, 53, 0.35)',
  lit: 'rgba(255, 70, 100, 0.55)',
};

// RGB triplets for sprites.
export const RGB = {
  goldCore: [255, 244, 222],
  goldGlow: [236, 186, 112],
  pastCore: [246, 222, 190],
  pastGlow: [214, 140, 96],
  crimson: [255, 36, 79],
  crimsonGlow: [176, 0, 53],
  dustWarm: [236, 220, 196],
};

export const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
