import os
import sys
import unittest
from unittest import mock

from backend.align import sepworker as sw


class ChildEnvTests(unittest.TestCase):
    def test_pack_env_with_duplicate_keys_does_not_raise(self):
        # Regression: the installed app crashed with TypeError because the pack env repeats HF_HUB_OFFLINE.
        env = sw._child_env({"HF_HUB_OFFLINE": "1", "TORCH_HOME": "X", "PYTHONNOUSERSITE": "1"})
        self.assertEqual(env["HF_HUB_OFFLINE"], "1")
        self.assertEqual(env["TORCH_HOME"], "X")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")

    def test_extra_overrides_defaults(self):
        self.assertEqual(sw._child_env({"PYTHONIOENCODING": "latin-1"})["PYTHONIOENCODING"], "latin-1")

    def test_frozen_leftovers_removed(self):
        fake = {"PATH": os.pathsep.join([r"C:\meipass", r"C:\Windows"]), "PYTHONHOME": "x", "_PYI_APPLICATION_HOME_DIR": "y",
                "PYTHONPATH": "z", "KEEP": "1"}
        with mock.patch.dict(os.environ, fake, clear=True), mock.patch.object(sys, "_MEIPASS", r"C:\meipass", create=True):
            env = sw._child_env({})
        self.assertNotIn("PYTHONHOME", env)
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("_PYI_APPLICATION_HOME_DIR", env)
        self.assertEqual(env["PATH"], r"C:\Windows")
        self.assertEqual(env["KEEP"], "1")


if __name__ == "__main__":
    unittest.main()
