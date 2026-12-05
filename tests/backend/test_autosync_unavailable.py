"""sync.auto state "unavailable" + reason whenever AutoSync cannot or need not run (frozen app without the
Auto-sync pack, no NVIDIA GPU, lyrics without timing, setting off, worker failure)."""

import unittest
from unittest import mock

import numpy as np

from backend.align.sepworker import SeparatorProcess
from backend.autosync import MEASURING, UNAVAILABLE, AutoSync, VocalEnvelope
from backend.runtime import pack

INFO = {"track_id": "t-1", "starts_ms": [10_000, 14_000, 18_000], "ends_ms": [14_000, 18_000, 22_000],
        "key": "k", "cached": None, "media_duration_ms": 200_000}


def make(sep, emitted):
    return AutoSync(lambda n, p: emitted.append(p), lambda: INFO, separator=sep, capture=False)


def frozen_without_pack(gpu=True):
    """worker_launch() -> None: not a dev venv with torch, no installed pack."""
    return mock.patch.multiple(pack, dev_torch_available=lambda: False, pack_ready=lambda *a, **k: False,
                               detect_nvidia=lambda: (object() if gpu else None),
                               worker_launch=lambda *a, **k: None)


class ReasonTests(unittest.TestCase):
    def check(self, emitted, reason):
        self.assertTrue(emitted)
        self.assertEqual((emitted[-1]["state"], emitted[-1].get("reason")), (UNAVAILABLE, reason))
        self.assertFalse(any(p["state"] == MEASURING for p in emitted), emitted)

    def test_pack_absent(self):
        with frozen_without_pack(gpu=True):
            sep = SeparatorProcess()
            self.assertEqual(sep.availability(), "pack_absent")
            self.assertEqual(sep.load(), "unavailable")  # worker_launch() -> None: nothing is started
            self.assertEqual(sep.unavailable_reason, "pack_absent")
            emitted = []
            make(sep, emitted)._switch_track(INFO)
        self.check(emitted, "pack_absent")

    def test_unsupported_gpu(self):
        with frozen_without_pack(gpu=False):
            sep = SeparatorProcess()
            emitted = []
            make(sep, emitted)._switch_track(INFO)
        self.check(emitted, "unsupported_gpu")

    def test_no_timing(self):
        emitted = []
        a = make(VocalEnvelope(), emitted)
        a._switch_track(dict(INFO, starts_ms=None))  # unsynced / instrumental / not_found
        self.check(emitted, "no_timing")

    def test_disabled(self):
        emitted = []
        a = make(VocalEnvelope(), emitted)
        a.set_enabled(False)
        a._switch_track(INFO)
        self.check(emitted, "disabled")

    def test_worker_error(self):
        class Broken(VocalEnvelope):
            def envelope(self, x, sr):
                self.mode = "unavailable"
                return np.zeros(0), "unavailable"
        emitted = []
        a = make(Broken(), emitted)
        a._tid = "t-1"
        a.process_window(np.zeros((2, 20_000), np.float32), 1000, 5.0, INFO["starts_ms"], INFO["ends_ms"])
        self.assertEqual((emitted[-1]["state"], emitted[-1]["reason"]), (UNAVAILABLE, "error"))

    def test_runnable_worker_measures_without_reason(self):
        emitted = []
        a = make(VocalEnvelope(), emitted)
        a._switch_track(INFO)
        self.assertEqual(emitted[-1]["state"], MEASURING)
        self.assertNotIn("reason", emitted[-1])

    def test_pack_installed_later_is_picked_up(self):
        with frozen_without_pack(gpu=True):
            sep = SeparatorProcess()
            sep.load()
        sep._avail = None
        with mock.patch.multiple(pack, dev_torch_available=lambda: False, pack_ready=lambda *a, **k: True,
                                 detect_nvidia=lambda: object()):
            self.assertIsNone(sep.availability())
        self.assertIsNone(sep.mode)  # a new start is allowed


if __name__ == "__main__":
    unittest.main()
