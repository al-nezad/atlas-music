"""Offline evaluation entrypoint on a synthetic EVAL.md-format feature file."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from backend.align.evaluate import evaluate, main
from backend.align.features import load_npz, to_db
from backend.align.synth import feats_for, make_song, write_npz


class EvaluateCliTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        rng = np.random.default_rng(3)
        self.lines = make_song(rng)
        f = feats_for(rng, self.lines, lambda t: t + 6.0, 200)
        write_npz(self.dir / "case.npz", f)
        (self.dir / "lrc.json").write_text(json.dumps({"lines": self.lines}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_errors_vs_constant_reference(self):
        out = evaluate(self.dir / "case.npz", self.dir / "lrc.json", ref_offset_ms=6120.0, prefixes=(30, 60),
                       media_duration_s=200)
        self.assertTrue(out["result"]["ok"])
        self.assertLess(out["errors"]["engine_segments"]["mae"], 100)
        self.assertGreater(out["errors"]["lrc_raw"]["mae"], 6000)
        self.assertEqual([p["capture_s"] for p in out["progressive"]], [30, 60])

    def test_cli_runs(self):
        self.assertEqual(main([str(self.dir / "case.npz"), str(self.dir / "lrc.json"), "--ref-offset-ms", "0",
                               "--json", "--prefixes", "30"]), 0)

    def test_linear_rms_is_converted_to_db(self):
        lin = np.array([0.0, 0.01, 0.1, 0.5])
        self.assertTrue(np.all(to_db(lin) < 0))
        self.assertTrue(np.array_equal(to_db(np.array([-60.0, -20.0])), np.array([-60.0, -20.0])))
        f = load_npz(self.dir / "case.npz")
        self.assertEqual(f["fps"], 100)


if __name__ == "__main__":
    unittest.main()
