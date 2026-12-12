"""Shared helpers for the ogretest unit tests (no ROM, no game executable).

Scratch folders go under `debug/out/unit-tests/` (gitignored) so no test uses a
system temporary directory.
"""

from __future__ import annotations

import shutil
import time
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from ogretest import recording  # noqa: E402

SCRATCH = ROOT / "debug" / "out" / "unit-tests"


class Scratch:
    """A fresh folder for one test; removed on exit."""

    def __init__(self, keep: bool = False):
        self.keep = keep
        self.path = SCRATCH / uuid.uuid4().hex[:12]

    def __enter__(self) -> Path:
        self.path.mkdir(parents=True, exist_ok=False)
        return self.path

    def __exit__(self, *exc) -> None:
        if self.keep:
            return
        # On Windows a process that was just killed can hold a file open for a
        # moment, so the first removal may leave part of the tree.
        for _ in range(20):
            shutil.rmtree(self.path, ignore_errors=True)
            if not self.path.exists():
                return
            time.sleep(0.1)


def sig(scene=4, step=0, nxt=0, cur=0, aux=0) -> dict[str, str]:
    return recording.make_sig(scene, step, nxt, cur, aux)


HEADER = {"rom": "0123456789abcdef", "commit": "test", "save": "", "save_fnv64": "", "speed": 4,
          "audio": "none", "renderer": "null", "env": {}, "mods": [], "replayable": True, "source": "record"}


def make_rec(segs, marks=None, header=None, end=None):
    """A parsed recording from [(sig, b, polls)] or [(sig, b, polls, x, y)]."""
    items = []
    for s in segs:
        d = {"sig": s[0], "b": s[1], "polls": s[2]}
        if len(s) > 3:
            d["x"], d["y"] = s[3], s[4]
        items.append(d)
    h = dict(HEADER)
    h.update(header or {})
    lines = recording.build(h, items, marks=marks, end=end or {"reason": "quit", "code": 0, "segments": len(items)})
    return recording.parse_lines(lines), lines
