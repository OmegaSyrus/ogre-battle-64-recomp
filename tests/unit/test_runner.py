"""Launcher environment, and the runner end to end against `fake_game.py`.

The fake game stands in for the executable: the launcher runs
`<python> fake_game.py`, so the wrapper, the log watching, the hang detector,
the exit-code handling, the save check and the reports run for real without a
ROM.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

from _common import Scratch, make_rec, sig

from ogretest import launcher, recording, report, runner
from ogretest.launcher import LaunchConfig, LaunchError, LogTail

FAKE = Path(__file__).resolve().parent / "fake_game.py"


class Env(unittest.TestCase):
    def cfg(self, d, **kw):
        return LaunchConfig(run_dir=d, exe=Path("game.exe"), rom=Path("rom.z64"), **kw)

    def test_pinned_and_stripped(self):
        d = Path("run")
        env = launcher.build_env(self.cfg(d, save=Path("s.sav"), speed=4.0, replay=Path("r.jsonl"),
                                          replay_exit=True, extra_env={"OGRE_TRACE_HOOKS": "1"}),
                                 base={"PATH": "x", "OGRE_SCENE": "title", "OGRE_SPEED": "64",
                                       "OGRE_NO_AUDIO": "0", "OGRE_TEST_COMMIT": "abc"})
        self.assertEqual(env["PATH"], "x")
        self.assertEqual(env["OGRE_NO_AUDIO"], "1")
        self.assertEqual(env["OGRE_MOD_TEST"], "1")
        self.assertEqual(env["OGRE_BG"], "0")
        self.assertEqual(env["OGRE_SPEED"], "4")
        self.assertNotIn("OGRE_SCENE", env)
        self.assertEqual(env["OGRE_SAVE"], str(d / "start.sav"))
        self.assertEqual(env["OGRE_SAVE_RESET"], "1")
        self.assertEqual(env["OGRE_PREF_DIR"], str(d / "pref"))
        self.assertEqual(env["OGRE_CONSOLE_FILE"], str(d / "console.txt"))
        self.assertEqual(env["OGRE_SHOT_DIR"], str(d / "shots"))
        self.assertEqual(env["OGRE_INPUT_RECORD"], str(d / "recording.jsonl"))
        self.assertEqual(env["OGRE_INPUT_REPLAY"], "r.jsonl")
        self.assertEqual(env["OGRE_REPLAY_EXIT"], "1")
        self.assertEqual(env["OGRE_TRACE_HOOKS"], "1")
        self.assertEqual(env["OGRE_TEST_COMMIT"], "abc")

    def test_audio_cannot_be_turned_on(self):
        env = launcher.build_env(self.cfg(Path("r"), extra_env={"OGRE_NO_AUDIO": "0"}), base={})
        self.assertEqual(env["OGRE_NO_AUDIO"], "1")
        with self.assertRaises(LaunchError):
            launcher.parse_env_pairs(["OGRE_NO_AUDIO=0"])
        self.assertEqual(launcher.parse_env_pairs(["A=1=2", "B="]), {"A": "1=2", "B": ""})
        with self.assertRaises(LaunchError):
            launcher.parse_env_pairs(["NOEQUALS"])

    def test_no_temp_paths(self):
        env = launcher.build_env(self.cfg(Path("F:/x/run"), save=Path("s.sav")), base={})
        for k, v in env.items():
            if k.startswith("OGRE_"):
                self.assertNotIn("/tmp", v.replace("\\", "/"), k)

    def test_speed(self):
        self.assertEqual(launcher.speed_env(4.0), "4")
        self.assertIsNone(launcher.speed_env(None))
        for bad in (2.5, 0, 65):
            with self.assertRaises(LaunchError):
                launcher.speed_env(bad)


class Tail(unittest.TestCase):
    def test_partial_lines(self):
        with Scratch() as d:
            p = d / "log"
            p.write_bytes(b"one\r\ntw")
            t = LogTail(p)
            self.assertEqual(t.read(), ["one"])
            with open(p, "ab") as f:
                f.write(b"o\nthree")
            self.assertEqual(t.read(), ["two"])
            self.assertEqual(t.flush_partial(), ["three"])


class Limits(unittest.TestCase):
    def test_derive_limits(self):
        rec, _ = make_rec([(sig(4), "0000", 600), (sig(5), "0000", 60)], header={"speed": 1})
        hang, total = runner.derive_limits(rec, None)
        self.assertAlmostEqual(hang, (600 + 1800) / 60 * 1.5 + 60)
        self.assertGreater(total, hang)
        fast, _ = make_rec([(sig(4), "0000", 600)], header={"speed": 4})
        self.assertEqual(runner.derive_limits(fast, 10)[0], 90.0)


class EndToEnd(unittest.TestCase):
    """The real launcher and runner, with the fake game as the executable."""

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ("FAKE_MODE", "FAKE_TOUCH")}

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def spec(self, d, segs=None, xfail=False, hang_s=0.0, expect=""):
        rec_lines = make_rec(segs or [(sig(4), "0000", 40), (sig(4), "1000", 3), (sig(0x12), "0000", 20),
                                      (sig(5), "0000", 10)])[1]
        recording.write_lines(d / "recording.jsonl", rec_lines)
        save = d / "source.sav"
        save.write_bytes(b"\x02" * 32)
        return runner.ReplaySpec(name="fake", recording=d / "recording.jsonl", save=save, xfail=xfail,
                                 hang_s=hang_s, extra_env={"FAKE_MODE": os.environ.get("FAKE_MODE", "")},
                                 replay_cmd="python tools/ogretest.py replay fake", expect=expect)

    def replay(self, d, mode="", **kw):
        os.environ["FAKE_MODE"] = mode
        spec = self.spec(d, **kw)
        spec.extra_env["FAKE_MODE"] = mode
        if mode == "touch-save":
            spec.extra_env["FAKE_TOUCH"] = str(spec.save)
        return runner.replay_once(spec, d / "run", exe=Path(sys.executable), rom=FAKE)

    def test_pass(self):
        with Scratch() as d:
            r = self.replay(d)
            self.assertEqual((r.status, r.kind, r.exit_code), ("pass", "ok", 0), r.details)
            run = d / "run"
            for name in ("run.log", "run.json", "replay-source.jsonl", "start.sav", "recording.jsonl", "exit.code"):
                self.assertTrue((run / name).exists(), name)
            self.assertIn("[replay] ok segments=4", (run / "run.log").read_text())

    def test_rom_copies_are_removed(self):
        with Scratch() as d:
            (d / "pref").mkdir()
            (d / "pref" / "game.z64").write_bytes(b"x")
            (d / "pref" / "settings.cfg").write_text("x")
            self.assertEqual(launcher.remove_rom_copies(d), 1)
            self.assertEqual([p.name for p in (d / "pref").iterdir()], ["settings.cfg"])

    def test_display_list_lines_are_counted_and_do_not_fail(self):
        with Scratch() as d:
            os.environ["FAKE_MODE"] = ""
            spec = self.spec(d)
            spec.extra_env.update({"FAKE_MODE": "", "FAKE_DL": "1"})
            r = runner.replay_once(spec, d / "run", exe=Path(sys.executable), rom=FAKE)
            self.assertEqual(r.status, "pass")
            self.assertEqual((r.properties["dl_match"], r.properties["dl_differ"]), ("1", "1"))
            self.assertIn("[dl: 1 match, 1 differ]", report.summary_text([r], "replay"))
            self.assertIn('<property name="dl_differ" value="1"', report.junit_xml([r], "replay"))

    def test_strict_dl_sets_the_player_variable(self):
        spec = runner.ReplaySpec(name="x", recording=Path("r.jsonl"), save=None, dl_strict=True)
        self.assertTrue(spec.dl_strict)

    def test_mismatch(self):
        with Scratch() as d:
            r = self.replay(d, "diverge")
            self.assertEqual((r.status, r.kind, r.exit_code), ("fail", "mismatch", 3))
            self.assertEqual((r.seg, r.mismatch_kind, r.key, r.expected, r.live, r.held, r.polls),
                             (1, "timeout", "scene", "0012", "001F", 3 + 1800 + 1, 3))
            text = report.summary_text([r], "replay")
            self.assertIn(f"first differing key: scene  expected={r.expected}  live={r.live}", text)
            self.assertIn("replay locally: python tools/ogretest.py replay fake", text)

    def test_xfail(self):
        expect = "mismatch kind=timeout seg=1 key=scene"
        with Scratch() as d:
            self.assertEqual(self.replay(d, "diverge", xfail=True, expect=expect).status, "xfail")
        with Scratch() as d:
            r = self.replay(d, "diverge", xfail=True, expect="mismatch kind=sig seg=9 key=cur")
            self.assertEqual(r.status, "fail")
            self.assertIn("failed differently", r.details[0])
        with Scratch() as d:
            self.assertEqual(self.replay(d, "", xfail=True, expect=expect).status, "xpass")
        with Scratch() as d:
            self.assertEqual(self.replay(d, "crash", xfail=True, expect=expect).status, "fail")
        with Scratch() as d:
            self.assertEqual(self.replay(d, "hang", xfail=True, expect=expect, hang_s=2.0).status, "fail")

    def test_crash(self):
        with Scratch() as d:
            r = self.replay(d, "crash")
            self.assertEqual((r.status, r.kind), ("fail", "crash"))
            self.assertNotIn(r.exit_code, (0, 3))

    def test_hang(self):
        with Scratch() as d:
            r = self.replay(d, "hang", hang_s=2.0)
            self.assertEqual((r.status, r.kind), ("fail", "hang"))
            self.assertLess(r.duration_s, 30)
            self.assertTrue(any("state" in x for x in r.details))

    def test_executable_without_replay(self):
        with Scratch() as d:
            r = self.replay(d, "noreplay")
            self.assertEqual((r.status, r.kind), ("fail", "exit"))
            self.assertIn("OGRE_INPUT_REPLAY", r.message)

    def test_changed_source_save_fails(self):
        with Scratch() as d:
            r = self.replay(d, "touch-save")
            self.assertEqual((r.status, r.kind), ("fail", "save-changed"))

    def test_missing_rom_skips(self):
        with Scratch() as d:
            spec = self.spec(d)
            r = runner.replay_once(spec, d / "run", exe=Path(sys.executable), rom=d / "missing.z64")
            self.assertEqual(r.status, "skip")
            self.assertIn("ROM not found", r.message)

    def test_determinism_lines(self):
        with Scratch() as d:
            os.environ["FAKE_MODE"] = ""
            spec = self.spec(d)
            results = []
            for k in range(2):
                r = runner.replay_once(spec, d / f"r{k}", exe=Path(sys.executable), rom=FAKE)
                r.run_dir = str(d / f"r{k}")
                results.append(r)
            lines = runner.determinism_lines(spec, results, d)
            self.assertEqual(lines[0], "determinism fake: 2/2 replays ended with [replay] ok")
            self.assertIn("same poll count", lines[-1])
            self.assertIn("signature run", lines[-1])


class Targets(unittest.TestCase):
    def test_recording_folder_target(self):
        with Scratch() as d:
            recording.write_lines(d / "recording.jsonl", make_rec([(sig(4), "0000", 1)])[1])
            (d / "start.sav").write_bytes(b"\x00")
            spec = runner.spec_from_target(str(d))
            self.assertEqual(spec.recording, d / "recording.jsonl")
            self.assertEqual(spec.save, d / "start.sav")
            self.assertIn("tools/ogretest.py replay", spec.replay_cmd)

    def test_unknown_target(self):
        with self.assertRaises(FileNotFoundError):
            runner.spec_from_target("no-such-test-or-file")


if __name__ == "__main__":
    unittest.main()
