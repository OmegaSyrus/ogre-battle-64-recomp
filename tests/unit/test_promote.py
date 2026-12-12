"""promote: trimming at a bookmark, refusal rules, the 3-of-3 gate, the files written."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from _common import Scratch, make_rec, sig

from ogretest import manifest, promote, recording
from ogretest.report import TestResult
from ogretest.replay_model import OK, ReplayModel, expand, run


def session_rec(taint=False, replayable=True):
    marks = [{"n": 1, "note": "title", "seg": 1, "polls_in_seg": 2, "sig": sig(4)},
             {"n": 2, "note": "load game", "seg": 3, "polls_in_seg": 5, "sig": sig(0x12)},
             {"n": 3, "note": "map", "seg": 5, "polls_in_seg": 1, "sig": sig(5)}]
    rec, lines = make_rec([(sig(4), "0000", 40), (sig(4), "1000", 3), (sig(4), "0000", 12),
                           (sig(0x12), "0000", 20), (sig(0x12), "8000", 2), (sig(5), "0000", 30)],
                          marks=marks, header={"replayable": replayable})
    if taint:
        lines.insert(3, '{"t":"taint","reason":"w"}')
    return lines


def write_session(d, lines):
    s = d / "session"
    (s / "start").mkdir(parents=True, exist_ok=True)
    recording.write_lines(s / "recording.jsonl", lines)
    (s / "start" / "start.sav").write_bytes(b"\x01" * 64)
    return s


class Trim(unittest.TestCase):
    def test_until_bookmark(self):
        rec = recording.parse_lines(session_rec())
        lines, info = recording.trim_until_bookmark(rec, 2)
        cut = recording.parse_lines(lines)
        self.assertEqual(len(cut.segments), 4)
        self.assertEqual([s.polls for s in cut.segments], [40, 3, 12, 5])   # polls_in_seg of mark 2
        self.assertEqual([m.n for m in cut.marks], [1, 2])
        self.assertEqual(cut.end["reason"], "trimmed")
        self.assertEqual(cut.end["segments"], 4)
        self.assertEqual(info["last_segment_polls"], 5)
        # Unchanged lines keep their text.
        self.assertEqual(lines[0], session_rec()[0])
        self.assertEqual(cut.segments[0].raw, rec.segments[0].raw)

    def test_the_trimmed_replay_checks_the_last_mark(self):
        rec = recording.parse_lines(session_rec())
        cut = recording.parse_lines(recording.trim_until_bookmark(rec, 2)[0])
        r = run(ReplayModel(cut), expand([(sig(4), 55), (sig(0x12), 40)]))
        self.assertEqual(r.status, OK)
        self.assertIn("[replay] mark n=2 seg=3", r.lines)

    def test_mark_on_the_first_poll_of_a_segment(self):
        rec = recording.parse_lines(recording.build({"speed": 1}, [
            {"sig": sig(4), "polls": 10}, {"sig": sig(5), "polls": 4}],
            marks=[{"n": 1, "seg": 1, "polls_in_seg": 0, "probe": {"army": "00000001"}}]))
        cut = recording.parse_lines(recording.trim_until_bookmark(rec, 1)[0])
        self.assertEqual([s.polls for s in cut.segments], [10, 0])
        model = ReplayModel(cut, probe_reader=lambda m: {"army": "00000001"})
        r = run(model, expand([(sig(4), 10), (sig(5), 5)]))
        self.assertEqual(r.status, OK)
        self.assertEqual(r.lines[-2:], ["[replay] mark n=1 seg=1", "[replay] ok segments=2 polls=10"])

    def test_dl_lines_up_to_the_cut_are_kept(self):
        lines = session_rec()
        dl_a = '{"t":"dl","seg":3,"polls_after":30,"ucode":"0123456789ABCDEF","hash":"FEDCBA9876543210"}'
        dl_b = '{"t":"dl","seg":5,"polls_after":30,"ucode":"0123456789ABCDEF","hash":"0000000000000001"}'
        lines.insert(-1, dl_a)
        lines.insert(-1, dl_b)
        rec = recording.parse_lines(lines)
        cut, _ = recording.trim_until_bookmark(rec, 2)
        self.assertIn(dl_a, cut)
        self.assertNotIn(dl_b, cut)

    def test_mark_at_the_end_of_its_segment_keeps_the_count(self):
        rec = recording.parse_lines(recording.build({"speed": 1}, [
            {"sig": sig(4), "polls": 10}, {"sig": sig(5), "polls": 4}],
            marks=[{"n": 1, "seg": 0, "polls_in_seg": 10}]))
        cut = recording.parse_lines(recording.trim_until_bookmark(rec, 1)[0])
        self.assertEqual([s.polls for s in cut.segments], [10])

    def test_missing_bookmark(self):
        rec = recording.parse_lines(session_rec())
        with self.assertRaisesRegex(recording.TrimError, r"no bookmark 7 .*bookmarks: 1, 2, 3"):
            recording.trim_until_bookmark(rec, 7)

    def test_bookmark_in_an_unclosed_segment(self):
        lines = [ln for ln in session_rec() if '"i":5' not in ln and '"t":"end"' not in ln]
        rec = recording.parse_lines(lines)
        with self.assertRaisesRegex(recording.TrimError, "never closed"):
            recording.trim_until_bookmark(rec, 3)

    def test_bad_until_form(self):
        rec = recording.parse_lines(session_rec())
        with self.assertRaises(promote.PromoteError):
            promote.prepare_lines(rec, "mark:2")


def fake_verify(statuses):
    it = iter(statuses)

    def verify(spec, k):
        st = next(it)
        if st == "pass":
            return TestResult(name=spec.name, status="pass", kind="ok")
        if st == "fail":         # the same mismatch every time
            return TestResult(name=spec.name, status="fail", kind="mismatch", mismatch_kind="timeout", seg=3,
                              key="scene", expected="0012", live="0004")
        if st == "fail-other":   # a mismatch at another segment
            return TestResult(name=spec.name, status="fail", kind="mismatch", mismatch_kind="sig", seg=5,
                              key="cur", expected="00000001", live="00000002")
        if st in ("hang", "crash"):
            return TestResult(name=spec.name, status="fail", kind=st)
        return TestResult(name=spec.name, status=st, kind=st)
    return verify


class Promote(unittest.TestCase):
    def run_promote(self, d, lines, statuses, **kw):
        s = write_session(d, lines)
        return promote.promote(s, kw.pop("name", "t1"), run_root=d / "runs", verify=fake_verify(statuses),
                               recordings_dir=d / "recordings", manifests_dir=d / "manifests", **kw)

    def test_accepted_writes_recording_save_and_manifest(self):
        with Scratch() as d:
            code, lines = self.run_promote(d, session_rec(), ["pass"] * 3, until="bookmark:2", sets=["smoke"],
                                           note="title to load game")
            self.assertEqual(code, 0, lines)
            rec = recording.load(d / "recordings" / "t1" / "recording.jsonl")
            self.assertEqual(len(rec.segments), 4)
            self.assertEqual((d / "recordings" / "t1" / "start.sav").read_bytes(), b"\x01" * 64)
            m = manifest.load(d / "manifests" / "t1.toml")
            self.assertEqual((m.name, m.sets, m.xfail, m.until, m.note), ("t1", ["smoke"], False, "bookmark:2",
                                                                         "title to load game"))
            self.assertEqual(m.recording_path(), d / "recordings" / "t1" / "recording.jsonl")
            self.assertEqual(m.source, "debug/out/unit-tests/%s/session" % d.name)   # no absolute path

    def test_source_outside_the_repository_is_the_folder_name(self):
        self.assertEqual(promote.source_label(Path("C:/Users/x/sessions/2026-12-04T07-00-00Z-ab12")),
                         "2026-12-04T07-00-00Z-ab12")

    def test_save_ref_keeps_the_save_out_of_tests(self):
        import os
        with Scratch() as d:
            saves = d / "saves"
            saves.mkdir()
            (saves / "private.sav").write_bytes(b"" * 64)
            old = os.environ.get("OGRE_TEST_SAVES")
            os.environ["OGRE_TEST_SAVES"] = str(saves)
            try:
                code, lines = self.run_promote(d, session_rec(), ["pass"] * 3, save_ref="private.sav")
                self.assertEqual(code, 0, lines)
                self.assertFalse((d / "recordings" / "t1" / "start.sav").exists())
                m = manifest.load(d / "manifests" / "t1.toml")
                self.assertEqual((m.save, m.save_name), ("", "private.sav"))
                self.assertEqual(m.save_path(), saves / "private.sav")
                (saves / "other.sav").write_bytes(b"" * 64)
                with self.assertRaisesRegex(promote.PromoteError, "differ"):
                    self.run_promote(d, session_rec(), ["pass"] * 3, save_ref="other.sav", name="t9")
            finally:
                if old is None:
                    os.environ.pop("OGRE_TEST_SAVES", None)
                else:
                    os.environ["OGRE_TEST_SAVES"] = old

    def test_refused_unless_three_of_three(self):
        with Scratch() as d:
            code, lines = self.run_promote(d, session_rec(), ["pass", "fail", "pass"])
            self.assertEqual(code, 1)
            self.assertIn("refused: 2 of 3", lines[-1])
            self.assertFalse((d / "recordings").exists())
            self.assertFalse((d / "manifests").exists())

    def test_xfail_needs_three_failures(self):
        with Scratch() as d:
            code, _ = self.run_promote(d, session_rec(), ["fail", "pass", "fail"], xfail=True)
            self.assertEqual(code, 1)
            code, lines = self.run_promote(d, session_rec(), ["fail"] * 3, xfail=True, name="t2")
            self.assertEqual(code, 0, lines)
            m = manifest.load(d / "manifests" / "t2.toml")
            self.assertTrue(m.xfail)
            self.assertEqual(m.expect, "mismatch kind=timeout seg=3 key=scene")

    def test_xfail_needs_the_same_mismatch_three_times(self):
        with Scratch() as d:
            code, lines = self.run_promote(d, session_rec(), ["fail", "fail-other", "fail"], xfail=True)
            self.assertEqual(code, 1)
            self.assertIn("same [replay] MISMATCH", lines[-1])
            code, lines = self.run_promote(d, session_rec(), ["hang", "hang", "hang"], xfail=True, name="t4")
            self.assertEqual(code, 1)
            code, lines = self.run_promote(d, session_rec(), ["crash"] * 3, xfail=True, name="t5")
            self.assertEqual(code, 1)
            self.assertFalse((d / "manifests").exists())

    def test_tainted_refused_without_force(self):
        with Scratch() as d:
            with self.assertRaisesRegex(promote.PromoteError, r"tainted \(w\)"):
                self.run_promote(d, session_rec(taint=True), ["pass"] * 3)
            code, lines = self.run_promote(d, session_rec(taint=True), ["pass"] * 3, force=True, name="t3")
            self.assertEqual(code, 0)
            self.assertIn("warning: --force", lines[0])

    def test_not_replayable_refused_without_force(self):
        with Scratch() as d:
            with self.assertRaisesRegex(promote.PromoteError, "replayable:false"):
                self.run_promote(d, session_rec(replayable=False), ["pass"] * 3)

    def test_existing_name_refused(self):
        with Scratch() as d:
            self.run_promote(d, session_rec(), ["pass"] * 3)
            with self.assertRaisesRegex(promote.PromoteError, "exists"):
                promote.promote(d / "session", "t1", run_root=d / "runs", verify=fake_verify(["pass"] * 3),
                                recordings_dir=d / "recordings", manifests_dir=d / "manifests")

    def test_bad_name(self):
        with Scratch() as d:
            with self.assertRaisesRegex(promote.PromoteError, "lowercase"):
                self.run_promote(d, session_rec(), ["pass"] * 3, name="Bad Name")

    def test_skip_when_a_replay_cannot_run(self):
        with Scratch() as d:
            code, lines = self.run_promote(d, session_rec(), ["skip"] * 3)
            self.assertEqual(code, 2)
            self.assertFalse((d / "manifests").exists())

    def test_fractional_speed_refused(self):
        with Scratch() as d:
            lines = session_rec()
            h = json.loads(lines[0])
            h["speed"] = 2.5
            lines[0] = json.dumps(h)
            with self.assertRaisesRegex(promote.PromoteError, "integer"):
                self.run_promote(d, lines, ["pass"] * 3)


if __name__ == "__main__":
    unittest.main()


class ScrubHeader(unittest.TestCase):
    """promote removes local absolute paths from a committed recording header."""

    def test_paths_become_file_names(self):
        import json
        from ogretest import promote as promote_mod
        line = json.dumps({"t": "header", "format": 1, "speed": 4,
                           "save": "C:/Users/someone/runs/r1/start.sav".replace("/", "\\"),
                           "env": {"OGRE_PREF_DIR": "F:/repo/debug/out/r1/pref".replace("/", "\\"),
                                   "OGRE_SPEED": "4", "OGRE_SHOT_DIR": "/home/x/shots/"}})
        obj = json.loads(promote_mod.scrub_header_line(line))
        self.assertEqual(obj["save"], "start.sav")
        self.assertEqual(obj["env"]["OGRE_PREF_DIR"], "pref")
        self.assertEqual(obj["env"]["OGRE_SHOT_DIR"], "shots")
        self.assertEqual(obj["env"]["OGRE_SPEED"], "4")
        self.assertEqual(obj["speed"], 4)

    def test_non_header_lines_are_untouched(self):
        from ogretest import promote as promote_mod
        seg = '{"t":"seg","i":0,"b":"0000","polls":3}'
        self.assertEqual(promote_mod.scrub_header_line(seg), seg)
