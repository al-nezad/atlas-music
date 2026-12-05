"""A8 Auto-sync pack: downloads, installer, launcher. Fake local HTTP server + tiny fake artifacts only."""

import hashlib
import io
import json
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from backend.runtime import manifest as mf
from backend.runtime import pack as pk
from backend.runtime.fetch import Cancelled, FetchError, fetch
from backend.runtime.gpu import Adapter, detect_nvidia


class FakeServer:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.truncate_once: set[str] = set()
        self.slow: set[str] = set()
        self.requests: list[tuple[str, str | None]] = []
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                srv.requests.append((self.path, rng))
                data = srv.files.get(self.path)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                start = 0
                if rng and rng.startswith("bytes="):
                    start = int(rng[6:].split("-")[0])
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                else:
                    self.send_response(200)
                body = data[start:]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.path in srv.truncate_once:
                    srv.truncate_once.discard(self.path)
                    self.wfile.write(body[: len(body) // 2])
                    self.wfile.flush()
                    self.connection.close()
                    return
                for i in range(0, len(body), 4096):
                    self.wfile.write(body[i:i + 4096])
                    if self.path in srv.slow:
                        time.sleep(0.01)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


HTTP = frozenset({"127.0.0.1"})


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeServer()
        self.dir = Path(tempfile.mkdtemp())
        self.data = bytes(range(256)) * 8192  # 2 MiB

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def get(self, path="/a.bin", data=None, digest=None, size=None, cancel=None, **kw):
        data = self.data if data is None else data
        self.srv.files[path] = data
        return fetch(self.srv.url(path), self.dir / "a.bin", digest or sha(data), size or len(data),
                     allowed=frozenset(), allow_http=HTTP, cancel=cancel or threading.Event(), **kw)

    def test_download_verify_and_reuse(self):
        seen = []
        p = self.get(progress=seen.append)
        self.assertEqual(p.read_bytes(), self.data)
        self.assertEqual(sum(seen), len(self.data))
        n = len(self.srv.requests)
        self.get()  # verified file reused: no request
        self.assertEqual(len(self.srv.requests), n)

    def test_resume_with_range(self):
        self.srv.truncate_once.add("/a.bin")
        with self.assertRaises(FetchError):
            self.get()
        self.assertTrue((self.dir / "a.bin.part").is_file())
        self.get()
        self.assertTrue(self.srv.requests[-1][1].startswith("bytes="))
        self.assertEqual((self.dir / "a.bin").read_bytes(), self.data)

    def test_hash_mismatch_discards(self):
        with self.assertRaises(FetchError):
            self.get(digest="0" * 64)
        self.assertFalse((self.dir / "a.bin.part").exists())
        self.assertFalse((self.dir / "a.bin").exists())

    def test_oversize_rejected(self):
        with self.assertRaises(FetchError):
            self.get(size=1000)

    def test_hosts(self):
        with self.assertRaises(FetchError):
            fetch("https://evil.example/x", self.dir / "x", "0" * 64, 1, allowed=mf.ALLOWED_HOSTS,
                  cancel=threading.Event())
        with self.assertRaises(FetchError):
            fetch(self.srv.url("/a.bin"), self.dir / "x", "0" * 64, 1, allowed=mf.ALLOWED_HOSTS,
                  cancel=threading.Event())  # plain http never allowed unless explicitly (tests)
        self.assertEqual(self.srv.requests, [])

    def test_cancel_keeps_partial_for_resume(self):
        self.srv.slow.add("/a.bin")
        cancel = threading.Event()
        threading.Timer(0.1, cancel.set).start()
        with self.assertRaises(Cancelled):
            self.get(cancel=cancel)
        self.assertTrue((self.dir / "a.bin.part").is_file())
        self.srv.slow.clear()
        self.get()
        self.assertEqual((self.dir / "a.bin").read_bytes(), self.data)


def fake_python_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("python.exe", b"MZ fake")
        z.writestr("python313.dll", b"fake")
        z.writestr("python313.zip", b"PK fake")
        z.writestr("python313._pth", "python313.zip\n.\n\n#import site\n")
    return buf.getvalue()


class FakeRunner:
    def __init__(self, fail_on=None, block=None):
        self.calls = []
        self.fail_on = fail_on
        self.block = block

    def __call__(self, argv, cancel):
        self.calls.append(argv)
        if self.block is not None and "-r" in argv:
            while not cancel.is_set():
                time.sleep(0.01)
            raise Cancelled()
        if self.fail_on and any(self.fail_on in a for a in argv):
            return 1
        if "-r" in argv:  # pip install: check it was asked for hashes and local wheels only
            assert "--require-hashes" in argv and "--no-index" in argv
            req = Path(argv[argv.index("-r") + 1]).read_text()
            assert "--hash=sha256:" in req
        return 0


class PackTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeServer()
        self.root = Path(tempfile.mkdtemp())
        self.events = []
        blobs = {"python": fake_python_zip(), "pip": b"pip wheel", "w1": b"wheel one" * 50,
                 "w2": b"wheel two" * 70, "demucs": b"demucs weights" * 100, "wav2vec2": b"w2v weights" * 90}
        names = {"python": "python-embed.zip", "pip": "pip-1-py3-none-any.whl", "w1": "a-1-py3-none-any.whl",
                 "w2": "b-2-py3-none-any.whl", "demucs": mf.HTDEMUCS.name, "wav2vec2": mf.WAV2VEC2.name}
        self.arts = []
        for key, data in blobs.items():
            path = "/" + names[key]
            self.srv.files[path] = data
            kind = key if key in ("python", "pip", "demucs", "wav2vec2") else "wheel"
            self.arts.append(mf.Artifact(names[key], self.srv.url(path), sha(data), len(data), kind))

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def mgr(self, runner=None, gpu=True, free=10 * 2 ** 30):
        return pk.PackManager(lambda n, p: self.events.append((n, p)), self.root, version="t1", artifacts=self.arts,
                              gpu_check=(lambda: Adapter("RTX", 0x10DE, 6000, False)) if gpu else (lambda: None),
                              allowed_hosts=frozenset(), allow_http=HTTP, free_bytes=lambda p: free,
                              runner=runner or FakeRunner())

    def wait_done(self, m, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end and m._thread is not None and m._thread.is_alive():
            time.sleep(0.02)

    def states(self):
        return [p["state"] for n, p in self.events]

    def test_full_install_layout_and_events(self):
        runner = FakeRunner()
        m = self.mgr(runner)
        self.assertEqual(m.install(), {"started": True})
        self.wait_done(m)
        st = self.states()
        self.assertEqual(st[-1], "ready")
        self.assertIn("downloading", st)
        self.assertIn("installing", st)
        self.assertLess(st.index("downloading"), st.index("installing"))
        for n, p in self.events:
            self.assertEqual(n, "autosync.pack")
            self.assertEqual(set(p), {"state", "progress", "bytes_done", "bytes_total", "message"})
            self.assertTrue(0.0 <= p["progress"] <= 1.0)
        prog = [p["progress"] for _, p in self.events]
        self.assertEqual(prog, sorted(prog))
        d = self.root / "t1"
        self.assertTrue(pk.pack_ready(self.root, "t1"))
        self.assertIn("import site", (d / "python" / "python313._pth").read_text())
        self.assertIn("..\\worker", (d / "python" / "python313._pth").read_text())
        self.assertEqual((d / "models" / "demucs" / "htdemucs.yaml").read_text(), mf.HTDEMUCS_YAML)
        self.assertTrue((d / "models" / "demucs" / mf.HTDEMUCS.name).is_file())
        self.assertTrue((d / "models" / "torch" / "hub" / "checkpoints" / mf.WAV2VEC2.name).is_file())
        self.assertFalse((self.root / "t1.tmp").exists())
        self.assertFalse((self.root / "downloads" / "t1").exists())
        self.assertEqual(len(runner.calls), 2)  # pip bootstrap + hashed install
        self.assertEqual(m.install()["reason"], "ready")

    def test_worker_launch_uses_pack(self):
        m = self.mgr()
        m.install()
        self.wait_done(m)
        with mock.patch.object(pk, "dev_torch_available", return_value=False):
            spec = pk.worker_launch(self.root, "t1")
        d = self.root / "t1"
        self.assertEqual(spec["argv"], [str(d / "python" / "python.exe"), "-m", "backend.align.sepworker"])
        self.assertEqual(spec["cwd"], str(d / "worker"))
        self.assertEqual(spec["env"]["TORCH_HOME"], str(d / "models" / "torch"))
        self.assertEqual(spec["env"]["STARLYRICS_DEMUCS_REPO"], str(d / "models" / "demucs"))
        for rel in pk.WORKER_FILES:
            self.assertEqual((d / "worker" / rel).read_bytes(), (pk.REPO_ROOT / rel).read_bytes())
        with mock.patch.object(pk, "dev_torch_available", return_value=False):
            self.assertIsNone(pk.worker_launch(self.root, "absent-version"))
        # Dev mode (an interpreter that can import torch) uses the current interpreter directly.
        # Forced via mock so the test does not depend on torch being installed (CI has no torch).
        with mock.patch.object(pk, "dev_torch_available", return_value=True):
            dev = pk.worker_launch(self.root, "absent-version")
        self.assertEqual(dev["argv"][1:], ["-m", "backend.align.sepworker"])

    def test_unsupported_without_nvidia(self):
        m = self.mgr(gpu=False)
        self.assertEqual(m.install()["reason"], "unsupported")
        self.assertEqual(self.events[-1][1]["state"], "unsupported")
        self.assertEqual(self.srv.requests, [])
        with mock.patch.object(pk, "dev_torch_available", return_value=False):
            self.assertEqual(m.refresh()["state"], "unsupported")

    def test_absent_state_when_gpu_but_no_pack(self):
        with mock.patch.object(pk, "dev_torch_available", return_value=False):
            self.assertEqual(self.mgr().refresh()["state"], "absent")

    def test_disk_space(self):
        m = self.mgr(free=1 * 2 ** 30)
        m.install()
        self.wait_done(m)
        self.assertEqual(self.events[-1][1]["state"], "error")
        self.assertIn("disk space", self.events[-1][1]["message"])
        self.assertEqual(self.srv.requests, [])

    def test_pip_failure_leaves_nothing_half_installed(self):
        m = self.mgr(FakeRunner(fail_on="-r"))
        m.install()
        self.wait_done(m)
        self.assertEqual(self.events[-1][1]["state"], "error")
        self.assertFalse((self.root / "t1").exists())
        self.assertFalse((self.root / "t1.tmp").exists())
        self.assertTrue((self.root / "downloads" / "t1").is_dir())  # retry resumes without re-downloading

    def test_cancel_and_remove(self):
        m = self.mgr(FakeRunner(block=True))
        m.install()
        end = time.monotonic() + 5
        while time.monotonic() < end and self.states()[-1:] != ["installing"]:
            time.sleep(0.02)
        m.cancel()
        self.assertEqual(self.events[-1][1]["state"], "absent")
        self.assertFalse((self.root / "t1.tmp").exists())
        m2 = self.mgr()
        m2.install()
        self.wait_done(m2)
        n_before = len(self.srv.requests)
        self.assertTrue(pk.pack_ready(self.root, "t1"))
        self.assertEqual(n_before, len(self.arts))  # second install reused the verified downloads
        with mock.patch.object(pk, "dev_torch_available", return_value=False):
            m2.remove()
        self.assertFalse((self.root / "t1").exists())
        self.assertEqual(self.events[-1][1]["state"], "absent")

    def test_tampered_artifact_is_error(self):
        self.srv.files["/a-1-py3-none-any.whl"] = b"tampered"
        m = self.mgr()
        m.install()
        self.wait_done(m)
        self.assertEqual(self.events[-1][1]["state"], "error")
        self.assertFalse((self.root / "t1").exists())


class ManifestTests(unittest.TestCase):
    def test_real_lock_file_parses_and_is_pinned(self):
        arts = mf.all_artifacts()
        names = {a.name.split("-")[0].lower() for a in arts if a.kind == "wheel"}
        self.assertTrue({"torch", "torchaudio", "demucs", "numpy"} <= names)
        torch = next(a for a in arts if a.name.startswith("torch-"))
        self.assertIn("+cu126-cp313-cp313-win_amd64.whl", torch.name)
        from urllib.parse import urlsplit
        for a in arts:
            self.assertRegex(a.sha256, r"^[0-9a-f]{64}$")
            self.assertGreater(a.size, 0)
            self.assertIn(urlsplit(a.url).hostname, mf.ALLOWED_HOSTS)
            self.assertEqual(urlsplit(a.url).scheme, "https")
        self.assertTrue(mf.HTDEMUCS.sha256.startswith("8726e21a"))  # matches Demucs' own file-name checksum
        self.assertGreater(sum(a.size for a in arts), 2 * 2 ** 30)

    def test_malformed_lock_rejected(self):
        with self.assertRaises(ValueError):
            mf.parse_lock("torch==2 @ https://x/torch.whl\n")
        with self.assertRaises(ValueError):
            mf.parse_lock("# only comments\n")
        with self.assertRaises(ValueError):
            mf.parse_lock("a==1 @ https://h/..%5Cevil.whl --hash=sha256:" + "0" * 64 + "  # size=1\n")


class GpuTests(unittest.TestCase):
    def test_detect(self):
        from backend.runtime import gpu
        intel = Adapter("Intel", 0x8086, 128, False)
        nv = Adapter("RTX 4050", 0x10DE, 6000, False)
        with mock.patch.object(gpu, "dxgi_adapters", return_value=[intel]), \
                mock.patch.object(gpu, "_nvidia_smi_present", return_value=False):
            self.assertIsNone(gpu.detect_nvidia())
        with mock.patch.object(gpu, "dxgi_adapters", return_value=[intel, nv]):
            self.assertEqual(gpu.detect_nvidia(), nv)
        with mock.patch.object(gpu, "dxgi_adapters", return_value=[]), \
                mock.patch.object(gpu, "_nvidia_smi_present", return_value=True):
            self.assertEqual(gpu.detect_nvidia().vendor_id, 0x10DE)

    def test_real_dxgi_does_not_crash(self):
        detect_nvidia()


class IntegrationTests(unittest.TestCase):
    def test_service_commands(self):
        from backend import service as service_mod
        from .test_service import FakeMedia

        class FakePack:
            def __init__(self):
                self.calls = []

            def install(self):
                self.calls.append("install")
                return {"started": True}

            def cancel(self, wait=5.0):
                self.calls.append("cancel")
                return {"cancelled": True}

            def remove(self):
                self.calls.append("remove")
                return {"removed": True}

            def refresh(self):
                return {}

        d = Path(tempfile.mkdtemp())
        try:
            fp = FakePack()
            svc = service_mod.LyricsService(lambda n, p: None, d, media=FakeMedia(), autosync=None, pack=fp)
            self.assertEqual(svc.command("autosync.pack_install", {})["data"], {"started": True})
            self.assertEqual(svc.command("autosync.pack_cancel", {})["data"], {"cancelled": True})
            self.assertEqual(svc.command("autosync.pack_remove", {})["data"], {"removing": True})
            self.assertEqual(svc.command("autosync.pack_install", {"x": 1})["error"], "INVALID_ARGUMENT")
            time.sleep(0.1)
            self.assertEqual(fp.calls, ["install", "cancel", "remove"])
            none = service_mod.LyricsService(lambda n, p: None, d, media=FakeMedia(), autosync=None)
            self.assertEqual(none.command("autosync.pack_install", {})["error"], "NOT_SUPPORTED")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_sepworker_unavailable_without_runtime(self):
        from backend.align import sepworker
        sp = sepworker.SeparatorProcess()
        with mock.patch("backend.runtime.pack.worker_launch", return_value=None), \
                mock.patch.object(sepworker.subprocess, "Popen") as popen:
            self.assertEqual(sp.load(), "unavailable")
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
