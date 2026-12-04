// Deterministic seeded randomness for the constellation layout.

/** 32-bit FNV-1a with a final avalanche step. */
export function hashString(s) {
  let h = 2166136261 >>> 0;
  const str = String(s);
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  h ^= h >>> 13;
  h = Math.imul(h, 0x5bd1e995);
  h ^= h >>> 15;
  return h >>> 0;
}

/** mulberry32 PRNG -> function returning [0,1). */
export function mulberry32(seed) {
  let a = seed >>> 0;
  return function next() {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** RNG seeded from several parts (e.g. track_id + line id). Has .range(a, b). */
export function rngFor(...parts) {
  const r = mulberry32(hashString(parts.join('␟')));
  r.range = (a, b) => a + (b - a) * r();
  return r;
}
