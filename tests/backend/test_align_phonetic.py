"""Phonetic evidence (CTC letter posteriors) in the global aligner, on synthetic posteriors.

No lyric text appears here: lines are made of generic letter strings."""

import unittest

import numpy as np

from backend.align.engine import align
from backend.align.phonetic import BLANK, LABELS, SEP, line_profiles, tokens
from backend.align.synth import feats_for, make_song

LETTERS = "ETAONIHSRDLUMWCFGYPBVK"


def fake_texts(rng, n, chorus_every=None):
    out = []
    for i in range(n):
        words = ["".join(rng.choice(list(LETTERS), size=rng.integers(2, 7))) for _ in range(rng.integers(3, 8))]
        out.append(" ".join(words))
    return out


def fake_posteriors(lines_media, texts, length_s, rng, fps=50, accuracy=0.35):
    """Posteriors that put `accuracy` of each sung frame's letter mass on the line's letters (in order),
    the rest spread randomly: a weak, noisy recogniser, roughly what wav2vec2 gives on singing."""
    T = int(length_s * fps)
    P = np.zeros((T, len(LABELS)), np.float32)
    P[:, BLANK] = 0.8
    P[:, 2:] = rng.dirichlet(np.ones(len(LABELS) - 2), size=T) * 0.2
    for (a, b), text in zip(lines_media, texts):
        tk = [t for t in tokens(text) if t > SEP]
        if not tk or b <= a:
            continue
        fa, fb = int(a * fps), int(b * fps)
        for f in range(max(0, fa), min(T, fb)):
            k = tk[min(len(tk) - 1, int((f - fa) / max(1, fb - fa) * len(tk)))]
            row = rng.dirichlet(np.ones(len(LABELS) - 2)) * (1 - accuracy) * 0.6
            P[f, 2:] = row
            P[f, k] += accuracy * 0.6
            P[f, BLANK] = 0.4
    return P / P.sum(axis=1, keepdims=True)


class PhoneticTests(unittest.TestCase):
    def test_tokens_and_profiles(self):
        self.assertEqual(tokens("ab cd"), [LABELS.index("A"), LABELS.index("B"), SEP, LABELS.index("C"),
                                           LABELS.index("D")])
        p = line_profiles("aaa bbb ccc", 3)
        self.assertEqual(p.shape, (3, len(LABELS)))
        self.assertAlmostEqual(p[0, LABELS.index("A")], 1.0)
        self.assertAlmostEqual(p[2, LABELS.index("C")], 1.0)
        self.assertEqual(line_profiles("", 3).sum(), 0)

    def test_phonetic_evidence_resolves_ambiguous_activity(self):
        """Evenly spaced lines + 10 s offset: activity alone is periodic-ambiguous at short captures; letter
        posteriors pin the right lines to the right audio."""
        rng = np.random.default_rng(4)
        lines = make_song(rng, even=True)
        texts = fake_texts(rng, len(lines))
        for l, t in zip(lines, texts):
            l["text"] = t
        off = 10.0
        f = feats_for(rng, lines, lambda t: t + off, 200)
        spans = [(l["start_ms"] / 1000 + off + 0.1, l["end_ms"] / 1000 + off - 0.3) for l in lines]
        f["phon"] = fake_posteriors(spans, texts, 200, rng)
        f["phon_fps"], f["phon_t0"] = 50, 0.0
        r = align(f, lines, media_duration_s=200)
        s = r.segment_at_media(100.0)
        self.assertIsNotNone(s, r.summary())
        self.assertAlmostEqual(s.offset_at(s.lyr_t0), off + 0.12, delta=0.2)
        # the same audio with WRONG lyrics (other letters) must not lock
        wrong = [dict(l, text=t) for l, t in zip(lines, fake_texts(np.random.default_rng(99), len(lines)))]
        rw = align(f, wrong, media_duration_s=200)
        sw = rw.segment_at_media(100.0)
        self.assertTrue(sw is None or abs(sw.offset_at(sw.lyr_t0) - (off + 0.12)) <= 0.3)

    def test_no_phon_is_neutral(self):
        rng = np.random.default_rng(5)
        lines = make_song(rng)
        f = feats_for(rng, lines, lambda t: t + 5, 200)
        r = align(f, lines, media_duration_s=200)
        self.assertTrue(r.ok)


if __name__ == "__main__":
    unittest.main()
