"""No game outlives its harness: job objects, stop without the wrapper handle,
kill_all. The game is `fake_game.py` in hang mode; Windows only where the
mechanism is a job object."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path

from _common import ROOT, Scratch, make_rec, sig

from ogretest import launcher, recording, winjob
from ogretest.launcher import GameRun, LaunchConfig

FAKE = Path(__file__).resolve().parent / "fake_game.py"


def hang_cfg(d: Path) -> LaunchConfig:
    recording.write_lines(d / "rec.jsonl", make_rec([(sig(4), "0000", 10)])[1])
    return LaunchConfig(run_dir=d / "run", exe=Path(sys.executable), rom=FAKE, replay=d / "rec.jsonl",
                        extra_env={"FAKE_MODE": "hang"})


def wait_dead(pid: int, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not winjob.pid_alive(pid):
            return True
        time.sleep(0.1)
    return False


class Lifetime(unittest.TestCase):
    def test_pid_alive(self):
        self.assertTrue(winjob.pid_alive(os.getpid()))
        self.assertFalse(winjob.pid_alive(0))

    def test_stop_from_another_handle_kills_the_game_first(self):
        with Scratch() as d:
            game = launcher.launch(hang_cfg(d), keepalive=True)
            pid = game.game_pid()
            other = GameRun(d / "run")          # what `ogretest stop` sees: no wrapper object
            other.kill()
            self.assertTrue(wait_dead(pid))
            self.assertIsNotNone(other.exit_code())
            game.wrapper.wait(timeout=10)

    @unittest.skipUnless(os.name == "nt", "job objects are Windows only")
    def test_a_killed_wrapper_takes_the_game_with_it(self):
        with Scratch() as d:
            game = launcher.launch(hang_cfg(d), keepalive=True)
            pid = game.game_pid()
            self.assertTrue(winjob.pid_alive(pid))
            game.wrapper.kill()
            game.wrapper.wait(timeout=10)
            self.assertTrue(wait_dead(pid), "the game survived its wrapper")

    @unittest.skipUnless(os.name == "nt", "job objects are Windows only")
    def test_a_dead_runner_takes_its_games_with_it(self):
        with Scratch() as d:
            script = textwrap.dedent(f"""
                import os, sys
                from pathlib import Path
                sys.path.insert(0, {str(ROOT / 'tools')!r})
                sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
                from ogretest import launcher
                from test_lifetime import hang_cfg
                game = launcher.launch(hang_cfg(Path({str(d)!r})))
                print(game.game_pid(), flush=True)
                os._exit(0)   # no cleanup at all: only the job can end the game
            """)
            out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
            pid = int(out.stdout.strip().splitlines()[-1])
            self.assertTrue(wait_dead(pid), "the game survived the runner")

    def test_kill_all_and_refuse_new_launches(self):
        with Scratch() as d:
            game = launcher.launch(hang_cfg(d))
            pid = game.game_pid()
            try:
                self.assertGreaterEqual(launcher.kill_all(), 1)
                self.assertTrue(wait_dead(pid))
                with self.assertRaises(launcher.LaunchError):
                    launcher.launch(hang_cfg(d))
            finally:
                launcher._STOPPING.clear()


if __name__ == "__main__":
    unittest.main()
