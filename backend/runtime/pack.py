"""Auto-sync pack installer + inference-worker launcher (PROTOCOL A8).

Layout: %LOCALAPPDATA%\\StarLyrics\\Runtime\\
    downloads\\<pack_version>\\      resumable downloads (*.part / verified files), deleted after install
    <pack_version>.tmp\\             build area (deleted on failure / cancel)
    <pack_version>\\                 finished pack (renamed atomically from .tmp)
        python\\                     python.org embeddable CPython + Lib\\site-packages (pip, torch, demucs ...)
        worker\\backend\\...         worker source (copied from the core on every launch if changed)
        models\\demucs\\             htdemucs.yaml + 955717e8-8726e21a.th  (STARLYRICS_DEMUCS_REPO)
        models\\torch\\hub\\checkpoints\\wav2vec2_fairseq_base_ls960_asr_ls960.pth  (TORCH_HOME)
        pack.json                   {"version": ..., "installed_at": ...}

Event `autosync.pack` {"state","progress","bytes_done","bytes_total","message"}; states
absent | unsupported | downloading | installing | ready | error.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

from . import manifest as mf
from .fetch import Cancelled, FetchError, fetch
from .gpu import detect_nvidia

log = logging.getLogger("starlyrics.backend.runtime.pack")

ABSENT, UNSUPPORTED, DOWNLOADING, INSTALLING, READY, ERROR = (
    "absent", "unsupported", "downloading", "installing", "ready", "error")
PIP_TIMEOUT_S = 1800
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
REPO_ROOT = Path(__file__).resolve().parents[2]

# worker source shipped as data in the frozen core (PyInstaller datas: <repo>/<f> -> worker/<f>)
WORKER_FILES = (
    "backend/__init__.py",
    "backend/align/__init__.py",
    "backend/align/sepworker.py",
    "backend/align/features.py",
    "backend/align/phonetic.py",
    "backend/align/engine.py",
    "backend/align/template.py",
)
PTH = "python313.zip\n.\nLib\\site-packages\n..\\worker\nimport site\n"


def runtime_root() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "StarLyrics" / "Runtime"


def pack_dir(root: Path | None = None, version: str = mf.PACK_VERSION) -> Path:
    return (root or runtime_root()) / version


def pack_ready(root: Path | None = None, version: str = mf.PACK_VERSION) -> bool:
    d = pack_dir(root, version)
    try:
        meta = json.loads((d / "pack.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return meta.get("version") == version and (d / "python" / "python.exe").is_file()


# ====================================================================== worker launch

def _worker_source_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    return Path(meipass) / "worker" if meipass else REPO_ROOT


def _sync_worker(dest: Path) -> None:
    """Copy the worker .py files of *this* core into the pack (so worker and core versions always match)."""
    src_root = _worker_source_dir()
    for rel in WORKER_FILES:
        src, dst = src_root / rel, dest / rel
        data = src.read_bytes()
        if not dst.is_file() or dst.read_bytes() != data:
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(dst)


def dev_torch_available() -> bool:
    """Running from source with an interpreter that has torch (developer machine)."""
    if getattr(sys, "frozen", False):
        return False
    try:
        return importlib.util.find_spec("torch") is not None
    except (ImportError, ValueError):
        return False


def worker_launch(root: Path | None = None, version: str = mf.PACK_VERSION) -> dict | None:
    """How to start the inference worker: {"argv", "cwd", "env"} or None if no runtime is available.
    Dev mode uses the current interpreter; otherwise the installed pack's python.exe."""
    if dev_torch_available():
        return {"argv": [sys.executable, "-m", "backend.align.sepworker"], "cwd": str(REPO_ROOT), "env": {}}
    if not pack_ready(root, version):
        return None
    d = pack_dir(root, version)
    try:
        _sync_worker(d / "worker")
    except OSError as e:
        log.warning("worker source sync failed: %s", type(e).__name__)
        return None
    env = {
        "TORCH_HOME": str(d / "models" / "torch"),
        "STARLYRICS_DEMUCS_REPO": str(d / "models" / "demucs"),
        "HF_HUB_OFFLINE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return {"argv": [str(d / "python" / "python.exe"), "-m", "backend.align.sepworker"],
            "cwd": str(d / "worker"), "env": env}


# ====================================================================== installer

class PackManager:
    def __init__(self, emit: Callable[[str, dict | None], None], root: Path | None = None, *,
                 version: str = mf.PACK_VERSION, artifacts: list[mf.Artifact] | None = None,
                 gpu_check: Callable[[], Any] = detect_nvidia, session=None,
                 allowed_hosts: frozenset[str] = mf.ALLOWED_HOSTS, allow_http: frozenset[str] = frozenset(),
                 free_bytes: Callable[[Path], int] | None = None, min_free: int = mf.MIN_FREE_BYTES,
                 runner: Callable[..., int] | None = None):
        self._emit_cb = emit
        self.root = Path(root) if root else runtime_root()
        self.version = version
        self._artifacts = artifacts
        self._gpu_check = gpu_check
        self._session = session
        self._allowed = allowed_hosts
        self._allow_http = allow_http
        self._free = free_bytes or (lambda p: shutil.disk_usage(p).free)
        self._min_free = min_free
        self._runner = runner or self._run_process
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._gpu: Any = None
        self._gpu_checked = False
        self.state: dict = {"state": ABSENT, "progress": 0.0, "bytes_done": 0, "bytes_total": 0, "message": None}

    # ------------------------------------------------------------------ public (thread-safe)

    def refresh(self) -> dict:
        """Re-evaluate the resting state (ready / unsupported / absent) and emit it."""
        with self._lock:
            busy = self._thread is not None and self._thread.is_alive()
        if not busy:
            if pack_ready(self.root, self.version) or dev_torch_available():
                self._set(READY, 1.0, message=None)
            elif not self._has_gpu():
                self._set(UNSUPPORTED, 0.0, message="Auto-sync needs an NVIDIA GPU")
            else:
                self._set(ABSENT, 0.0, message=None)
        return dict(self.state)

    def install(self) -> dict:
        """Start (or resume) the install in the background. Returns {"started": bool}."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return {"started": False, "reason": "busy"}
            if pack_ready(self.root, self.version):
                self._set(READY, 1.0)
                return {"started": False, "reason": "ready"}
            if not self._has_gpu():
                self._set(UNSUPPORTED, 0.0, message="Auto-sync needs an NVIDIA GPU")
                return {"started": False, "reason": "unsupported"}
            self._cancel = threading.Event()
            self._thread = threading.Thread(target=self._install_thread, args=(self._cancel,),
                                            name="starlyrics-pack", daemon=True)
            self._thread.start()
            return {"started": True}

    def cancel(self, wait: float = 5.0) -> dict:
        with self._lock:
            t = self._thread
            self._cancel.set()
        if t is not None and t is not threading.current_thread():
            t.join(wait)
        return {"cancelled": t is not None}

    def remove(self) -> dict:
        self.cancel()
        for p in (pack_dir(self.root, self.version), self.root / f"{self.version}.tmp",
                  self.root / "downloads" / self.version):
            shutil.rmtree(p, ignore_errors=True)
        self.refresh()
        return {"removed": not pack_dir(self.root, self.version).exists()}

    # ------------------------------------------------------------------ internals

    def _has_gpu(self) -> bool:
        if not self._gpu_checked:
            try:
                self._gpu = self._gpu_check()
            except Exception:
                self._gpu = None
            self._gpu_checked = True
        return bool(self._gpu)

    def _set(self, state: str, progress: float | None = None, done: int | None = None, total: int | None = None,
             message: str | None = None) -> None:
        s = {"state": state,
             "progress": round(max(0.0, min(1.0, progress if progress is not None else self.state["progress"])), 4),
             "bytes_done": int(done if done is not None else self.state["bytes_done"]),
             "bytes_total": int(total if total is not None else self.state["bytes_total"]),
             "message": message}
        self.state = s
        try:
            self._emit_cb("autosync.pack", dict(s))
        except Exception as e:
            log.warning("pack emit failed: %s", type(e).__name__)

    def _install_thread(self, cancel: threading.Event) -> None:
        tmp = self.root / f"{self.version}.tmp"
        try:
            self._install(cancel, tmp)
        except Cancelled:
            shutil.rmtree(tmp, ignore_errors=True)
            log.info("auto-sync pack install cancelled")
            self._set(ABSENT, 0.0, 0, 0, message="Cancelled")  # downloads kept: next install resumes
        except (FetchError, OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as e:
            shutil.rmtree(tmp, ignore_errors=True)
            log.warning("auto-sync pack install failed: %s", e if isinstance(e, FetchError) else type(e).__name__)
            msg = str(e) if isinstance(e, (FetchError, ValueError)) else f"Install failed ({type(e).__name__})"
            self._set(ERROR, message=msg[:200])
        except Exception as e:
            shutil.rmtree(tmp, ignore_errors=True)
            log.error("auto-sync pack install crashed: %s", type(e).__name__)
            self._set(ERROR, message="Install failed")

    def _install(self, cancel: threading.Event, tmp: Path) -> None:
        arts = self._artifacts if self._artifacts is not None else mf.all_artifacts()
        total = sum(a.size for a in arts)
        dl = self.root / "downloads" / self.version
        dl.mkdir(parents=True, exist_ok=True)
        have = sum((dl / a.name).stat().st_size for a in arts if (dl / a.name).is_file())
        have += sum((dl / (a.name + ".part")).stat().st_size for a in arts if (dl / (a.name + ".part")).is_file())
        # ~6 GB = downloads (~2.9 GB) + unpacked install (~3 GB); bytes already downloaded count as done
        if self._free(self.root) < self._min_free - have:
            raise ValueError(f"Not enough disk space (need about {self._min_free / 2 ** 30:.0f} GB free)")

        done = [0]
        last_emit = [0.0]

        def progress(n: int) -> None:
            done[0] += n
            now = time.monotonic()
            if now - last_emit[0] >= 0.25:
                last_emit[0] = now
                self._set(DOWNLOADING, 0.9 * done[0] / total, done[0], total)

        self._set(DOWNLOADING, 0.0, 0, total)
        paths: dict[str, Path] = {}
        for a in arts:
            if cancel.is_set():
                raise Cancelled()
            paths[a.name] = fetch(a.url, dl / a.name, a.sha256, a.size, allowed=self._allowed, cancel=cancel,
                                  progress=progress, session=self._session, allow_http=self._allow_http)
        self._set(INSTALLING, 0.9, total, total)

        shutil.rmtree(tmp, ignore_errors=True)
        py = tmp / "python"
        py.mkdir(parents=True)
        py_zip = next(a for a in arts if a.kind == "python")
        with zipfile.ZipFile(paths[py_zip.name]) as z:
            for m in z.namelist():
                if m.startswith(("/", "\\")) or ".." in Path(m).parts:
                    raise ValueError("unsafe path in python archive")
            z.extractall(py)
        pth = next(py.glob("python3*._pth"), None)
        if pth is None or not (py / "python.exe").is_file():
            raise ValueError("python archive incomplete")
        pth.write_text(PTH.replace("python313.zip", pth.stem + ".zip"), encoding="ascii")
        (py / "Lib" / "site-packages").mkdir(parents=True, exist_ok=True)
        (tmp / "worker").mkdir()

        pip = next(a for a in arts if a.kind == "pip")
        whl = str(paths[pip.name])
        boot = ("import runpy, sys; w = sys.argv[1]; sys.path.insert(0, w); "
                "sys.argv = ['pip', 'install', '--no-index', '--no-deps', '--disable-pip-version-check', "
                "'--no-warn-script-location', w]; runpy.run_module('pip', run_name='__main__', alter_sys=True)")
        self._check(self._runner([str(py / "python.exe"), "-c", boot, whl], cancel), "pip bootstrap")
        self._set(INSTALLING, 0.93)

        wheels = [a for a in arts if a.kind == "wheel"]
        if wheels:
            req = tmp / "requirements-local.txt"
            req.write_text("".join(f"{paths[a.name]} --hash=sha256:{a.sha256}\n" for a in wheels), encoding="utf-8")
            self._check(self._runner([str(py / "python.exe"), "-m", "pip", "install", "--no-index", "--no-deps",
                                      "--require-hashes", "--disable-pip-version-check", "--no-warn-script-location",
                                      "--no-compile", "-r", str(req)], cancel), "pip install")
            req.unlink(missing_ok=True)
        self._set(INSTALLING, 0.98)

        for a in arts:
            if a.kind == "demucs":
                d = tmp / "models" / "demucs"
                d.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(paths[a.name], d / a.name)
                (d / "htdemucs.yaml").write_text(mf.HTDEMUCS_YAML, encoding="utf-8")
            elif a.kind == "wav2vec2":
                d = tmp / "models" / "torch" / "hub" / "checkpoints"
                d.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(paths[a.name], d / a.name)
        (tmp / "pack.json").write_text(json.dumps({"version": self.version, "installed_at": int(time.time())}),
                                       encoding="utf-8")
        if cancel.is_set():
            raise Cancelled()
        final = pack_dir(self.root, self.version)
        shutil.rmtree(final, ignore_errors=True)
        tmp.replace(final)  # atomic: the pack is either complete or absent
        shutil.rmtree(dl, ignore_errors=True)
        log.info("auto-sync pack %s installed", self.version)
        self._set(READY, 1.0, total, total)

    @staticmethod
    def _check(rc: int, what: str) -> None:
        if rc != 0:
            raise ValueError(f"{what} failed (exit {rc})")

    @staticmethod
    def _run_process(argv: list[str], cancel: threading.Event) -> int:
        env = dict(os.environ, PYTHONNOUSERSITE="1", PIP_NO_INPUT="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
        env.pop("PYTHONPATH", None)
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=env, creationflags=_CREATE_NO_WINDOW)
        t0 = time.monotonic()
        while True:
            try:
                return proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                if cancel.is_set() or time.monotonic() - t0 > PIP_TIMEOUT_S:
                    proc.kill()
                    proc.wait(5)
                    if cancel.is_set():
                        raise Cancelled() from None
                    raise subprocess.SubprocessError("timeout") from None
