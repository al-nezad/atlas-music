// Renderer-side visual estimate of word moments for line_synced lyrics (PROTOCOL v1.1 §A3).
// Pure functions: never mutate the payload. Only the first word's time (= line start_ms) is real;
// the UI labels these songs "Line sync · words estimated". First word = start_ms + small lead-in.

const MS_PER_SYLLABLE = 600; // cap only: slow singing must not be overtaken
const SPAN_OF_LINE = 0.95;
const LEAD_IN_MS = 0;        // was 120; removed: looked late on screen (auto-sync handles LRC bias)
const MIN_GAP_MS = 120;
const PAUSE_WEIGHT = 0.6; // extra weight after , . ? ! ; :
const MAX_WORD_CHARS = 48;

/** Rough English syllable count: vowel groups, silent trailing 'e', min 1. */
export function syllables(word) {
  const w = String(word ?? '').toLowerCase().replace(/[^a-z]/g, '');
  if (!w) return 1;
  let g = (w.match(/[aeiouy]+/g) || []).length;
  if (g > 1 && /[^aeiouy]e$/.test(w) && !/[^aeiouy]le$/.test(w)) g--; // "name", "done" (but "little")
  if (g > 1 && /[^aeiouy]es$|[^aeiouy]ed$/.test(w) && !/(ted|ded|ses|zes|ces|ges)$/.test(w)) g--; // "lives", "burned" (but "wanted", "places")
  return Math.max(1, g);
}

/**
 * @param line { text, start_ms, end_ms } (a line_synced line)
 * @returns [{ text, start_ms, end_ms }] one per whitespace-separated word, or [] if untimed/empty.
 */
export function estimateWordTimes(line) {
  const text = String(line?.text ?? '').replace(/\s+/g, ' ').trim();
  const start = line?.start_ms;
  if (!text || typeof start !== 'number' || !Number.isFinite(start)) return [];
  const words = text.split(' ').filter(Boolean).map((t) => t.slice(0, MAX_WORD_CHARS));
  const n = words.length;
  const end = typeof line.end_ms === 'number' && Number.isFinite(line.end_ms) && line.end_ms > start ? line.end_ms : null;

  const syl = words.map(syllables);
  const weight = words.map((t, i) => syl[i] + (/[,.?!;:]$/.test(t) ? PAUSE_WEIGHT : 0));
  const sumSyl = syl.reduce((a, b) => a + b, 0);
  const lineDur = end != null ? end - start : (sumSyl * MS_PER_SYLLABLE) / SPAN_OF_LINE;
  const lead = Math.min(LEAD_IN_MS, lineDur * 0.1);
  const t0 = start + lead;
  const dur = lineDur - lead;

  // reveal span: never stretched by long lines/gaps; words at least MIN_GAP apart when the line allows it
  const minGap = Math.min(MIN_GAP_MS, dur / Math.max(1, n));
  let span = Math.min(SPAN_OF_LINE * dur, sumSyl * MS_PER_SYLLABLE);
  span = Math.max(span, Math.min(SPAN_OF_LINE * dur, (n - 1) * minGap));

  // birth of word i is proportional to the weight of the words before it (first word exactly at start)
  const totalBefore = weight.slice(0, n - 1).reduce((a, b) => a + b, 0) || 1;
  const births = new Array(n);
  let cum = 0;
  for (let i = 0; i < n; i++) {
    births[i] = i === 0 ? t0 : Math.max(t0 + (span * cum) / totalBefore, births[i - 1] + minGap);
    cum += weight[i];
  }
  const lineEnd = end ?? start + lineDur;
  return words.map((t, i) => ({
    text: t,
    start_ms: Math.round(births[i]),
    end_ms: Math.round(i + 1 < n ? births[i + 1] : Math.min(lineEnd, births[i] + Math.max(400, weight[i] * MS_PER_SYLLABLE))),
  }));
}
