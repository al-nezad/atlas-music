// Visual tokens for the constellation. Warm sand/gold words on near-black, crimson accents.

export const FONT_FAMILY = '"Segoe UI Variable", "Segoe UI", sans-serif';
export const BG = '#08080D';
export const CRIMSON = '#FF244F';
export const CRIMSON_GLOW = '#B00035';

// Label fill styles (alpha is part of the style; line visibility multiplies via globalAlpha).
export const LABEL = {
  upcoming: 'rgba(214, 182, 138, 0.80)', // sand
  past: 'rgba(178, 128, 108, 0.42)',     // muted, faintly crimson-tinted sand
  active: 'rgb(248, 228, 192)',          // bright gold-cream
  lit: 'rgba(242, 216, 172, 0.96)',      // line_synced current line
  static: 'rgba(214, 182, 138, 0.82)',   // unsynced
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
  goldCore: [250, 232, 198],
  goldGlow: [214, 168, 104],
  pastCore: [205, 130, 124],
  pastGlow: [150, 30, 58],
  crimson: [255, 36, 79],
  crimsonGlow: [176, 0, 53],
  dustWarm: [236, 220, 196],
};

export const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
