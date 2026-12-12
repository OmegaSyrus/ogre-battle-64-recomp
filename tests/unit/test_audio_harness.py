"""Audio checks in the harness: manifest keys, run environment, and replay outcomes.

The replays run against `fake_game.py`, which writes a capture the way
app/src/audio_capture.cpp does when `OGRE_AUDIO_CAPTURE` is set (`FAKE_AUDIO`
selects a clean tone, no capture, a clipping run or silence).
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

from _common import Scratch, make_rec, sig

from ogretest import audio, launcher, manifest, recording, runner
from ogretest.launcher import LaunchConfig

FAKE = Path(__file__).resolve().parent / "fake_game.py"

BASE = 'name = "t"\nrecording = "tests/recordings/t/recording.jsonl"\n'


class ManifestKeys(unittest.TestCase):
    def test_defaults(self):
        m = manifest.loads(BASE)
        self.assertEqual(m.audio, "check")
        spec = m.audio_spec()
        self.assertEqual((spec.mode, spec.sound, spec.device_model, spec.rate_tolerance), ("check", [], False, 0.0))
        # Defaults are not written back.
        self.assertNotIn("audio", manifest.dumps(m))

    def test_round_trip(self):
        text = BASE + ('audio = "report"\naudio_sound = ["04", "12"]\naudio_device_model = true\n'
                       'audio_rate_tolerance = 0.02\naudio_max_gap_ms = 400\naudio_max_clicks = 2\n')
        m = manifest.loads(text)
        again = manifest.loads(manifest.dumps(m))
        self.assertEqual(again.audio_spec(), m.audio_spec())
        self.assertEqual(again.audio_spec().sound, ["04", "12"])
        self.assertEqual(again.audio_rate_tolerance, 0.02)

    def test_bad_values(self):
        for extra in ('audio = "loud"\n', 'audio_sound = [4]\n', 'audio_sound = "04"\n',
                      'audio_rate_tolerance = 0.02\n', 'audio_max_gap_ms = -1\n',
                      'audio_device_model = 1\n'):
            with self.assertRaises(manifest.ManifestError, msg=extra):
                manifest.loads(BASE + extra)


class Environment(unittest.TestCase):
    def setUp(self):
        self.saved = os.environ.get("OGRE_TEST_AUDIO")

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("OGRE_TEST_AUDIO", None)
        else:
            os.environ["OGRE_TEST_AUDIO"] = self.saved

    def test_capture_path_and_model(self):
        d = Path("run")
        os.environ.pop("OGRE_TEST_AUDIO", None)
        self.assertEqual(audio.env(audio.AudioSpec(), d), {"OGRE_AUDIO_CAPTURE": str(d / "audio.wav")})
        self.assertEqual(audio.env(audio.AudioSpec(device_model=True), d)["OGRE_AUDIO_CAPTURE_DEVICE_MODEL"], "1")
        self.assertEqual(audio.env(audio.AudioSpec(mode="off"), d), {})

    def test_override(self):
        os.environ["OGRE_TEST_AUDIO"] = "off"
        self.assertEqual(audio.env(audio.AudioSpec(), Path("run")), {})
        os.environ["OGRE_TEST_AUDIO"] = "report"
        self.assertEqual(audio.AudioSpec(mode="check").effective_mode(), "report")
        os.environ["OGRE_TEST_AUDIO"] = "nonsense"
        self.assertEqual(audio.AudioSpec(mode="check").effective_mode(), "check")

    def test_capture_keeps_audio_off(self):
        cfg = LaunchConfig(run_dir=Path("run"), exe=Path("g.exe"), rom=Path("r.z64"),
                           extra_env=audio.env(audio.AudioSpec(), Path("run")))
        env = launcher.build_env(cfg, base={})
        self.assertEqual(env["OGRE_NO_AUDIO"], "1")
        self.assertIn("OGRE_AUDIO_CAPTURE", env)


class Replay(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ("FAKE_MODE", "FAKE_AUDIO", "OGRE_TEST_AUDIO")}
        os.environ.pop("OGRE_TEST_AUDIO", None)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def replay(self, d, fake_audio="", mode="", spec_audio=None):
        rec_lines = make_rec([(sig(4), "0000", 40), (sig(4), "1000", 3), (sig(0x12), "0000", 20),
                              (sig(5), "0000", 10)])[1]
        recording.write_lines(d / "recording.jsonl", rec_lines)
        save = d / "source.sav"
        save.write_bytes(b"\x02" * 32)
        os.environ["FAKE_MODE"] = mode
        os.environ["FAKE_AUDIO"] = fake_audio
        spec = runner.ReplaySpec(name="fake", recording=d / "recording.jsonl", save=save,
                                 extra_env={"FAKE_MODE": mode, "FAKE_AUDIO": fake_audio},
                                 audio=spec_audio or audio.AudioSpec())
        return runner.replay_once(spec, d / "run", exe=Path(sys.executable), rom=FAKE)

    def test_clean_capture_passes_with_properties(self):
        with Scratch() as d:
            r = self.replay(d)
            self.assertEqual((r.status, r.kind), ("pass", "ok"), r.details)
            self.assertEqual(r.properties["audio_clip_runs"], "0")
            self.assertIn("audio_rms_dbfs", r.properties)
            rep = json.loads((d / "run" / "audio.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["failures"], [])
            self.assertIn("04", rep["scenes"])

    def test_missing_capture_fails(self):
        with Scratch() as d:
            r = self.replay(d, fake_audio="none")
            self.assertEqual((r.status, r.kind), ("fail", "audio"))
            self.assertIn("OGRE_AUDIO_CAPTURE", r.message)

    def test_clipping_fails_check_and_not_report(self):
        with Scratch() as d:
            r = self.replay(d, fake_audio="clip")
            self.assertEqual((r.status, r.kind), ("fail", "audio"))
            self.assertIn("clip_runs", r.message)
        with Scratch() as d:
            r = self.replay(d, fake_audio="clip", spec_audio=audio.AudioSpec(mode="report"))
            self.assertEqual(r.status, "pass")
            self.assertTrue(any("clip_runs" in x for x in r.details), r.details)

    def test_expected_sound(self):
        with Scratch() as d:
            r = self.replay(d, spec_audio=audio.AudioSpec(sound=["04"]))
            self.assertEqual(r.status, "pass", r.details)
        with Scratch() as d:
            r = self.replay(d, fake_audio="silent", spec_audio=audio.AudioSpec(sound=["04"]))
            self.assertEqual((r.status, r.kind), ("fail", "audio"))
            self.assertIn("scene 04", r.message)

    def test_off_writes_nothing(self):
        with Scratch() as d:
            r = self.replay(d, fake_audio="clip", spec_audio=audio.AudioSpec(mode="off"))
            self.assertEqual(r.status, "pass")
            self.assertFalse((d / "run" / "audio.wav").exists())

    def test_a_mismatch_keeps_its_own_result(self):
        with Scratch() as d:
            r = self.replay(d, fake_audio="clip", mode="diverge")
            self.assertEqual((r.status, r.kind), ("fail", "mismatch"))
            self.assertTrue(any(x.startswith("audio check:") for x in r.details), r.details)


if __name__ == "__main__":
    unittest.main()
