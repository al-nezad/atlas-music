"""Loopback capture in its own process (the backend's AutoSync Demucs load stalls the GIL for seconds,
which made PortAudio drop frames when capture shared its process). Audio stays in memory only.

stdin commands (one JSON per line) -> one JSON reply per line on stdout:
  {"cmd":"rms","since":wall_ms}                          -> {"rms": float}
  {"cmd":"finish","w0":..,"w1":..,"case":..,"track_id":..,"clocks":[clock.sync payloads]}
      -> slices the contiguous segment covering [w0,w1], computes features (Demucs), writes
         .eval/features/<case>.npz, replies {"ok":true,"seconds","t0_media_ms","gaps","segments",
         "slice_first_sample_wall_ms","callbacks":[[wall,frames],...]} and exits.
  {"cmd":"abort"} -> exits.
"""

from __future__ import annotations

import json
import sys

import numpy as np


def reply(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    from tools.eval.live import FEAT_DIR, Capture, media_at
    cap = Capture()
    try:
        cap.start()
    except Exception as e:
        reply({"ready": False, "error": f"{type(e).__name__}: {e}"})
        return
    reply({"ready": True, "sr": cap.sr, "ch": cap.ch})
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        cmd = msg.get("cmd")
        if cmd == "rms":
            reply({"rms": cap.rms_since(float(msg["since"]))})
        elif cmd == "abort":
            cap.stop()
            reply({"ok": False, "aborted": True})
            return
        elif cmd == "finish":
            cap.stop()
            x, w0, gaps, summ = cap.slice(float(msg["w0"]), float(msg["w1"]))
            cbs = cap.callback_log()
            cap.chunks = []
            t0 = media_at(msg.get("clocks") or [], msg["track_id"], w0)
            out = {"ok": False, "seconds": round(x.shape[1] / cap.sr, 2), "t0_media_ms": t0, "gaps": gaps,
                   "segments": summ, "slice_first_sample_wall_ms": w0, "callbacks": cbs, "sr": cap.sr}
            if x.shape[1] > 20 * cap.sr and t0 is not None:
                from tools.eval.features import compute_features
                f = compute_features(x, cap.sr, t0_media_s=t0 / 1000.0)
                del x
                FEAT_DIR.mkdir(parents=True, exist_ok=True)
                np.savez_compressed(FEAT_DIR / f"{msg['case']}.npz", t0_media_ms=np.float64(t0), **f)
                out["ok"] = True
            reply(out)
            return


if __name__ == "__main__":
    main()
