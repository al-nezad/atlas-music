import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class StartupImportTest(unittest.TestCase):
    def run_py(self, code):
        env = {k: v for k, v in os.environ.items() if k != 'OPENBLAS_NUM_THREADS'}
        return subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env, capture_output=True,
                              text=True, timeout=60)

    def test_app_main_sets_openblas_threads_and_loads_no_heavy_modules(self):
        r = self.run_py("import sys, os, app.main; "
                        "print(os.environ.get('OPENBLAS_NUM_THREADS')); "
                        "print(sorted(m for m in ('torch','demucs','torchaudio','numpy','backend.service','backend.autosync') if m in sys.modules))")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.strip().splitlines()
        self.assertEqual(lines[0], '2')
        self.assertEqual(lines[1], '[]')      # app shell imports none of them; backend loads lazily

    def test_backend_service_import_does_not_load_torch(self):
        # Guard for the cold-start target: torch/demucs only when AutoSync actually separates.
        r = self.run_py("import sys, app.main, backend.service; "
                        "print([m for m in ('torch','demucs','torchaudio') if m in sys.modules])")
        if r.returncode != 0 and 'No module named' in r.stderr:
            self.skipTest('backend not importable here')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), '[]')

    def test_explicit_override_respected(self):
        env = dict(os.environ, OPENBLAS_NUM_THREADS='7')
        r = subprocess.run([sys.executable, '-c', "import os, app.main; print(os.environ['OPENBLAS_NUM_THREADS'])"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), '7')


if __name__ == '__main__':
    unittest.main()
