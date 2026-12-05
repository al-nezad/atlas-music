"""Write .eval/proposed_estimate.patch from .eval/results/b1_heldout.json (never edits estimate.js).

  python -m tools.eval.b1_patch [best_constants|best_song]
"""

from __future__ import annotations

import json
import re
import sys

from tools.eval.b1_tune import SONG_FN
from tools.eval.lrc import EVAL_DIR, ROOT

SRC = ROOT / "frontend" / "renderer" / "estimate.js"


def main(which: str = "best_constants"):
    cfg = json.loads((EVAL_DIR / "results" / "b1_heldout.json").read_text())[which]
    src = SRC.read_text(encoding="utf-8")
    for k, v in cfg.items():
        if k.startswith("_"):
            continue
        src, n = re.subn(rf"const {k} = [^;]+;", f"const {k} = {json.dumps(v)};", src)
        assert n == 1, k
    if which == "best_song":
        consts = cfg["_song"]
        head = "\n".join(f"const {k} = {v};" for k, v in consts.items())
        src += ("\n// Proposed (B1 eval): per-song singing rate from all lines; renderer would call this once per\n"
                "// lyrics payload instead of estimateWordTimes per line.\n" + head + "\n" + SONG_FN)
    import difflib
    orig = SRC.read_text(encoding="utf-8")
    d = "".join(difflib.unified_diff(orig.splitlines(True), src.splitlines(True),
                                     "a/frontend/renderer/estimate.js", "b/frontend/renderer/estimate.js"))
    (EVAL_DIR / "proposed_estimate.patch").write_text(d, encoding="utf-8", newline="\n")
    print(f"wrote .eval/proposed_estimate.patch ({which}, {len(d.splitlines())} lines)")


if __name__ == "__main__":
    main(*sys.argv[1:])
