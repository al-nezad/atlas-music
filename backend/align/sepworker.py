"""Demucs vocal separation in a separate worker process.

torch + CUDA + htdemucs cost ~1.2-1.4 GB working set / 2+ GB private memory. If they load in the app
process, that memory stays for the whole session. Here they live in a child process instead:
  - started lazily on the first separation request;
  - exits after IDLE_S without work (the client kills it; the child also exits on its own idle timeout
    and when its stdin closes, i.e. when the app dies);
  - the app process never imports torch.

Wire format (stdin/stdout of the child, both trusted: our own interpreter and code): 4-byte little-endian
length + pickle. Requests: {"op": "sep", "id", "gen", "x": float32 (ch, n), "sr"} | {"op": "quit"}.
Replies: {"op": "hello", "mode", "pid"} once, then {"id", "gen", "vocal_db", "onset", "ms", "peak_mib"} or
{"id", "error"}. Audio crosses the pipe in memory only; nothing is written to disk.

Client = `SeparatorProcess`, a drop-in for autosync.VocalEnvelope (load / envelope / mode / last_ms / peak_mib).
"""

from __future__ import annotations

import logging
import os
import pickle
import queue
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("atlasmusic.backend.sepworker")

IDLE_S = 120.0
# fp16 wav2vec2: posteriors match fp32 (99.8 % argmax agreement, mean |diff| 1e-4) and GPU peak drops 937 -> 774
# MiB, but the fp16 CUDA kernels raise the worker working set 1285 -> 2047 MiB (target <= 1.5 GB): off by default
PHON_FP16 = os.environ.get("ATLASMUSIC_PHON_FP16", "0") == "1"
PHONETIC = os.environ.get("ATLASMUSIC_PHONETIC", "1") != "0"  # wav2vec2 letter posteriors (on: wrong-song locks 0.19 % of 1040 trials)
CHILD_IDLE_S = 180.0        # the child's own safety net
START_TIMEOUT_S = 90.0      # torch import + model load (cold disk) can take a while
REQ_TIMEOUT_S = 30.0
ROOT = Path(__file__).resolve().parents[2]

# Variables a frozen (PyInstaller) parent sets that must not leak into the pack's own python.exe.
_LEAKY_ENV = ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONEXECUTABLE", "_MEIPASS2", "TCL_LIBRARY", "TK_LIBRARY")


def _child_env(extra: dict) -> dict:
    """Environment for the inference worker: the parent's, minus frozen-app leftovers, plus our settings.

    `extra` (from worker_launch) wins over the defaults. Built with update() — a dict(**a, **b) form raised
    TypeError when both carried the same key (HF_HUB_OFFLINE), which killed AutoSync in the installed app."""
    env = dict(os.environ)
    for k in list(env):
        if k in _LEAKY_ENV or k.startswith("_PYI_"):
            env.pop(k, None)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass and env.get("PATH"):   # keep the frozen app's bundled DLL dir off the child's DLL search path
        mp = os.path.normcase(os.path.normpath(meipass))
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep)
                                      if p and os.path.normcase(os.path.normpath(p)) != mp)
    env.update({"HF_HUB_OFFLINE": "1", "PYTHONIOENCODING": "utf-8"})
    env.update(extra or {})
    return env


def _write(stream, obj) -> None:
    data = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
    stream.write(struct.pack("<I", len(data)))
    stream.write(data)
    stream.flush()


def _read(stream):
    head = stream.read(4)
    if len(head) < 4:
        return None
    (n,) = struct.unpack("<I", head)
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return pickle.loads(bytes(buf))


# ====================================================================== child

def _trim_working_set() -> None:
    """Return pages touched only while loading (weights staging, import-time data) to the OS."""
    try:
        import ctypes
        import gc
        gc.collect()
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = ctypes.c_void_p
        ctypes.windll.psapi.EmptyWorkingSet(ctypes.c_void_p(k.GetCurrentProcess()))
    except Exception:
        pass


def _child_main() -> int:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")  # weights are cached; never contact the network
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing else may write to the reply channel
    mode, model, torch = "unavailable", None, None
    try:
        import torch  # noqa: F811
        if torch.cuda.is_available():
            from demucs.pretrained import get_model
            repo = os.environ.get("ATLASMUSIC_DEMUCS_REPO")  # A8 pack: local weights, never download
            model = get_model("htdemucs", repo=Path(repo)) if repo else get_model("htdemucs")
            model.to("cuda").eval()
            mode = "cuda"
        else:
            mode = "fallback"
    except Exception as e:  # torch / demucs missing or broken
        print(f"sepworker: separation unavailable: {type(e).__name__}", file=sys.stderr)
    _write(stdout, {"op": "hello", "mode": mode, "pid": os.getpid()})
    _trim_working_set()
    if mode != "cuda":
        return 0
    from demucs.apply import apply_model
    import torchaudio

    from .features import rms_db, spectral_flux

    last = [time.monotonic()]

    def watchdog():
        while True:
            time.sleep(5.0)
            if time.monotonic() - last[0] > CHILD_IDLE_S:
                os._exit(0)

    threading.Thread(target=watchdog, daemon=True).start()
    while True:
        msg = _read(stdin)
        last[0] = time.monotonic()
        if msg is None or msg.get("op") == "quit":
            return 0
        if msg.get("op") != "sep":
            continue
        rid, gen = msg.get("id"), msg.get("gen")
        try:
            t0 = time.perf_counter()
            x = np.asarray(msg["x"], dtype=np.float32)
            sr = int(msg["sr"])
            if x.ndim == 1:
                x = np.stack([x, x])
            if x.shape[0] == 1:
                x = np.concatenate([x, x])
            x = x[:2]
            t = torch.from_numpy(np.ascontiguousarray(x))
            if sr != model.samplerate:
                t = torchaudio.functional.resample(t, sr, model.samplerate)
            torch.cuda.reset_peak_memory_stats()
            with torch.inference_mode():
                out = apply_model(model, t.unsqueeze(0).to("cuda"), device="cuda", split=True, overlap=0.1,
                                  progress=False)[0]
                voc = out[model.sources.index("vocals")].mean(0).float().cpu().numpy()
            peak = torch.cuda.max_memory_allocated() / 2 ** 20
            del out
            torch.cuda.empty_cache()
            vdb = rms_db(voc, model.samplerate).astype(np.float32)
            on = spectral_flux(voc, model.samplerate).astype(np.float32)[: vdb.size]
            on = np.concatenate([on, np.zeros(vdb.size - on.size, np.float32)])
            phon = None
            if PHONETIC:
                try:  # CTC letter posteriors of the same vocals (after Demucs: GPU use stays sequential)
                    from .phonetic import posteriors
                    phon = posteriors(voc, model.samplerate, half=PHON_FP16)["phon_post"]
                    peak = max(peak, torch.cuda.max_memory_allocated() / 2 ** 20)
                except Exception as e:
                    print(f"sepworker: phonetic failed: {type(e).__name__}", file=sys.stderr)
            _write(stdout, {"id": rid, "gen": gen, "vocal_db": vdb, "onset": on, "phon": phon,
                            "ms": (time.perf_counter() - t0) * 1000, "peak_mib": peak})
        except Exception as e:
            _write(stdout, {"id": rid, "gen": gen, "error": type(e).__name__})


# ====================================================================== client (app process)

class SeparatorProcess:
    """VocalEnvelope-compatible client of the worker process. Not thread-safe: one caller thread (AutoSync)."""

    def __init__(self, idle_s: float = IDLE_S, python: str | None = None):
        self.mode: str | None = None       # "cuda" | "fallback" | "unavailable"
        self.last_ms = 0.0
        self.peak_mib = 0.0
        self.last_onset: np.ndarray | None = None
        self.last_phon: np.ndarray | None = None
        self.child_pid: int | None = None
        self.starts = 0
        self._idle_s = idle_s
        self._python = python  # None: resolved by backend.runtime.pack.worker_launch (dev venv or A8 pack)
        self.unavailable_reason: str | None = None
        self._avail: tuple | None = None
        self._proc: subprocess.Popen | None = None
        self._q: queue.Queue = queue.Queue()
        self._last_used = 0.0
        self._rid = 0
        self._lock = threading.Lock()

    # -------------------------------------------------------------- lifecycle
    def _start(self) -> str:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if self._python:  # explicit interpreter (tests / tools)
            spec = {"argv": [self._python, "-m", "backend.align.sepworker"], "cwd": str(ROOT), "env": {}}
        else:  # A8: dev venv with torch, else the installed Auto-sync pack's python.exe + shipped worker source
            from ..runtime.pack import worker_launch
            spec = worker_launch()
            if spec is None:
                log.info("separation worker unavailable: Auto-sync pack not installed")
                self.unavailable_reason = self.availability() or "pack_absent"
                return "unavailable"
        env = _child_env(spec["env"])
        try:
            proc = subprocess.Popen(spec["argv"], cwd=spec["cwd"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    env=env, creationflags=flags)
        except Exception as e:
            log.warning("separation worker failed to start: %s", type(e).__name__)
            self.unavailable_reason = "error"
            return "unavailable"
        self._q = queue.Queue()
        q = self._q

        def reader():
            try:
                while True:
                    m = _read(proc.stdout)
                    q.put(m)
                    if m is None:
                        return
            except Exception:
                q.put(None)

        threading.Thread(target=reader, name="atlasmusic-sepworker-reader", daemon=True).start()
        try:
            hello = q.get(timeout=START_TIMEOUT_S)
        except queue.Empty:
            hello = None
        if not hello or hello.get("op") != "hello":
            self._kill(proc)
            log.warning("separation worker did not start")
            self.unavailable_reason = "error"
            return "unavailable"
        self._proc = proc
        self.child_pid = hello.get("pid")
        self.starts += 1
        self._last_used = time.monotonic()
        log.info("separation worker up (pid %s, %s)", self.child_pid, hello.get("mode"))
        if hello.get("mode") != "cuda":
            self.stop()
        return hello.get("mode") or "unavailable"

    def availability(self) -> str | None:
        """Why the worker cannot run here, without starting it: None (can run) | "unsupported_gpu" (no NVIDIA
        GPU) | "pack_absent" (no Auto-sync runtime: frozen app without the pack). Cached for 30 s, so a pack
        installed meanwhile is picked up."""
        if self._python:
            return None
        now = time.monotonic()
        if self._avail is not None and now - self._avail[0] < 30.0:
            return self._avail[1]
        reason = None
        try:
            from ..runtime import pack
            if not pack.dev_torch_available():
                if pack.detect_nvidia() is None:
                    reason = "unsupported_gpu"
                elif not pack.pack_ready():
                    reason = "pack_absent"
        except Exception as e:
            log.debug("availability check failed: %s", type(e).__name__)
        self._avail = (now, reason)
        if reason is None and self.mode == "unavailable" and self.unavailable_reason in ("pack_absent",
                                                                                          "unsupported_gpu"):
            self.mode = None  # the pack was installed: allow a new start
        return reason

    def load(self) -> str:
        with self._lock:
            if self.mode in ("fallback", "unavailable"):
                return self.mode
            if self._proc is None or self._proc.poll() is not None:
                self._proc = None
                self.mode = self._start()
            return self.mode

    @staticmethod
    def _kill(proc) -> None:
        try:
            if proc.poll() is None:
                try:
                    _write(proc.stdin, {"op": "quit"})
                except Exception:
                    pass
                try:
                    proc.wait(1.0)
                except Exception:
                    proc.kill()
                    proc.wait(2.0)
        except Exception:
            pass
        for s in (proc.stdin, proc.stdout):
            try:
                s.close()
            except Exception:
                pass

    def stop(self) -> None:
        """Idempotent. Kills the worker (app exit / idle)."""
        with self._lock:
            p, self._proc = self._proc, None
        if p is not None:
            self._kill(p)
            log.info("separation worker stopped")

    def idle_check(self) -> None:
        if self._proc is not None and time.monotonic() - self._last_used > self._idle_s:
            log.info("separation worker idle for %.0f s: stopping", self._idle_s)
            self.stop()

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    # -------------------------------------------------------------- work
    def envelope(self, x: np.ndarray, sr: int) -> tuple[np.ndarray, str]:
        """x: (channels, n) float32 -> (vocal dB envelope at 100 Hz, mode). Also sets last_onset."""
        t0 = time.perf_counter()
        self.last_onset = None
        self.last_phon = None
        mode = self.load()
        if mode == "fallback":
            from ..autosync import band_envelope_db
            mono = x.mean(axis=0) if x.ndim == 2 else x
            env = band_envelope_db(mono, sr)
            self.last_ms = (time.perf_counter() - t0) * 1000
            return env, mode
        if mode != "cuda" or self._proc is None:
            return np.zeros(0), "unavailable" if mode != "cuda" else mode
        self._rid += 1
        rid = self._rid
        self._last_used = time.monotonic()
        try:
            _write(self._proc.stdin, {"op": "sep", "id": rid, "gen": None, "x": np.ascontiguousarray(x, np.float32),
                                      "sr": int(sr)})
            deadline = time.monotonic() + REQ_TIMEOUT_S
            while True:
                m = self._q.get(timeout=max(0.1, deadline - time.monotonic()))
                if m is None:
                    raise OSError("worker exited")
                if m.get("id") == rid:
                    break  # replies to timed-out earlier requests are dropped
        except Exception as e:
            log.warning("separation request failed: %s", type(e).__name__)
            self.stop()
            return np.zeros(0), "cuda"
        self._last_used = time.monotonic()
        if "error" in m:
            log.warning("separation failed in worker: %s", m["error"])
            return np.zeros(0), "cuda"
        self.peak_mib = float(m.get("peak_mib", 0.0))
        self.last_ms = (time.perf_counter() - t0) * 1000
        self.last_onset = np.asarray(m.get("onset")) if m.get("onset") is not None else None
        self.last_phon = np.asarray(m.get("phon")) if m.get("phon") is not None else None
        return np.asarray(m["vocal_db"], dtype=np.float64), "cuda"


if __name__ == "__main__":
    sys.exit(_child_main())
