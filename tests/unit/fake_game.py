"""A stand-in for the game executable, for the runner's integration tests.

The launcher runs `<exe> <rom>`; the tests pass the Python interpreter as the
exe and this file as the "ROM". The script follows the replay contract:

- reads `OGRE_INPUT_REPLAY`, and drives `ogretest.replay_model.ReplayModel`
  with the recording's own signature timeline as the live signature;
- prints the `[replay]` lines and exits 0 on ok or 3 on a mismatch when
  `OGRE_REPLAY_EXIT=1`;
- copies the recording to `OGRE_INPUT_RECORD` (what the game received);
- refuses to run without `OGRE_NO_AUDIO=1`.

`FAKE_MODE` selects a failure: `hang` (prints start, then sleeps), `crash`
(exit 0xC0000005), `diverge` (the live signature leaves the recording at the
middle segment), `noreplay` (prints nothing about replay and exits 0),
`touch-save` (appends a byte to the file named by `FAKE_TOUCH`). `FAKE_DL=1`
prints one display-list match and one differ line.
"""

from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "tools"))

from ogretest import recording, replay_model  # noqa: E402


def main() -> int:
    out = sys.stdout
    if os.environ.get("OGRE_NO_AUDIO") != "1":
        print("[fake] OGRE_NO_AUDIO is not 1", flush=True)
        return 9
    mode = os.environ.get("FAKE_MODE", "")
    print("[boot] fake game", flush=True)
    if mode == "noreplay":
        return 0
    if mode == "touch-save":
        with open(os.environ["FAKE_TOUCH"], "ab") as f:
            f.write(b"\x00")
    path = os.environ.get("OGRE_INPUT_REPLAY")
    if not path:
        return 0
    rec = recording.load(path)
    if os.environ.get("OGRE_INPUT_RECORD"):
        shutil.copyfile(path, os.environ["OGRE_INPUT_RECORD"])
    model = replay_model.ReplayModel(rec, path=path)
    print(model.lines[0], file=out, flush=True)
    if os.environ.get("FAKE_DL"):
        print("[replay] dl seg=0 match expected=0123456789ABCDEF:1111111111111111 "
              "live=0123456789ABCDEF:1111111111111111 window=3", file=out, flush=True)
        print("[replay] dl seg=2 differ expected=0123456789ABCDEF:1111111111111111 "
              "live=0123456789ABCDEF:2222222222222222 window=3", file=out, flush=True)
    if mode == "hang":
        time.sleep(600)
        return 0
    if mode == "crash":
        return 0xC0000005 if os.name == "nt" else 139
    boot = [(recording.make_sig(9), 30)]
    live = list(replay_model.timeline(rec, boot=boot, tail=rec.segments[-1].sig, tail_polls=5))
    if mode == "diverge":
        mid = sum(s.polls for s in rec.segments[: len(rec.segments) // 2]) + 30
        bad = recording.make_sig(0x1F)
        live = live[:mid] + [bad] * 4000
    printed = 1
    for sig in live:
        model.poll(sig)
        for ln in model.lines[printed:]:
            print(ln, file=out, flush=True)
        printed = len(model.lines)
        if model.status != replay_model.RUNNING:
            break
    if model.status == replay_model.OK:
        return 0
    if model.status == replay_model.MISMATCH and os.environ.get("OGRE_REPLAY_EXIT") == "1":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
