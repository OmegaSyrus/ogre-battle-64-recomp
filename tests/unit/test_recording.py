"""Recording format: parse/write round trip, validation, signature compare."""

from __future__ import annotations

import json
import unittest

from _common import HEADER, make_rec, sig

from ogretest import recording
from ogretest.recording import RecordingError, first_diff


class RoundTrip(unittest.TestCase):
    def test_build_parse_serialize_is_byte_identical(self):
        rec, lines = make_rec([(sig(4), "0000", 412), (sig(4), "1000", 3, 0.5, -1.0), (sig(0x12), "0000", 90)],
                              marks=[{"n": 1, "note": "here", "seg": 1, "polls_in_seg": 2, "sig": sig(4),
                                      "probe": {"mission_cursor": "1A2B3C4D"}}])
        self.assertEqual(recording.serialize(rec), lines)

    def test_dl_lines_round_trip(self):
        rec, lines = make_rec([(sig(4), "0000", 40), (sig(5), "0000", 50)])
        dl = '{"t":"dl","seg":1,"polls_after":30,"ucode":"0123456789abcdef","hash":"FEDCBA9876543210"}'
        lines.insert(-1, dl)
        rec = recording.parse_lines(lines)
        self.assertEqual(recording.serialize(rec), lines)
        d = rec.dls[0]
        self.assertEqual((d.seg, d.polls_after, d.ucode, d.hash), (1, 30, "0123456789ABCDEF", "FEDCBA9876543210"))
        self.assertEqual(rec.warnings, [])
        bad = list(lines)
        bad[-2] = '{"t":"dl","seg":1,"polls_after":30,"ucode":"12","hash":"FEDCBA9876543210"}'
        with self.assertRaisesRegex(RecordingError, "16 hex"):
            recording.parse_lines(bad)

    def test_unchanged_lines_keep_their_text(self):
        raw = [json.dumps({"t": "header", "format": 1, "sig_version": 1, **HEADER}),
               '{"t":"seg","i":0,"sig":{"scene":"0004","step":"0000","next":"0000","cur":"00000000","aux":"00"},'
               '"b":"0000","x":0.300000012,"y":-1,"polls":7}',
               '{"t":"end","reason":"quit","code":0,"segments":1}']
        rec = recording.parse_lines(raw)
        self.assertEqual(recording.serialize(rec), raw)
        self.assertAlmostEqual(rec.segments[0].x, 0.300000012)
        self.assertEqual(rec.segments[0].y, -1.0)

    def test_fields(self):
        rec, _ = make_rec([(sig(4), "0000", 10), (sig(5), "8000", 20)],
                          header={"replayable": False, "speed": 2})
        self.assertEqual(rec.speed, 2.0)
        self.assertFalse(rec.replayable)
        self.assertEqual(rec.total_polls(), 30)
        self.assertEqual(rec.max_segment_polls(), 20)
        self.assertEqual(rec.end["reason"], "quit")
        self.assertEqual(rec.segments[1].b, "8000")

    def test_write_and_load(self):
        from _common import Scratch
        rec, lines = make_rec([(sig(4), "0000", 1)])
        with Scratch() as d:
            p = d / "r.jsonl"
            recording.write_lines(p, lines)
            self.assertEqual(p.read_bytes().count(b"\r"), 0)
            again = recording.load(p)
            self.assertEqual(recording.serialize(again), lines)


class Validation(unittest.TestCase):
    def lines(self):
        return make_rec([(sig(4), "0000", 5), (sig(5), "0000", 5)])[1]

    def test_header_first(self):
        lines = self.lines()
        with self.assertRaisesRegex(RecordingError, "first line must be the header"):
            recording.parse_lines(lines[1:])

    def test_segment_index_sequence(self):
        lines = self.lines()
        obj = json.loads(lines[2])
        obj["i"] = 5
        lines[2] = json.dumps(obj)
        with self.assertRaisesRegex(RecordingError, "segment index 5, expected 1"):
            recording.parse_lines(lines)

    def test_signature_width(self):
        lines = self.lines()
        obj = json.loads(lines[1])
        obj["sig"]["cur"] = "123"
        lines[1] = json.dumps(obj)
        with self.assertRaisesRegex(RecordingError, "'cur'"):
            recording.parse_lines(lines)

    def test_missing_key(self):
        lines = self.lines()
        obj = json.loads(lines[1])
        del obj["sig"]["aux"]
        lines[1] = json.dumps(obj)
        with self.assertRaisesRegex(RecordingError, "no 'aux'"):
            recording.parse_lines(lines)

    def test_format(self):
        lines = self.lines()
        obj = json.loads(lines[0])
        obj["format"] = 2
        lines[0] = json.dumps(obj)
        with self.assertRaisesRegex(RecordingError, "format 2"):
            recording.parse_lines(lines)

    def test_truncated_last_line_is_dropped(self):
        lines = self.lines()[:-1]          # no end line: a crash
        lines.append('{"t":"seg","i":2,"sig":{"sce')
        rec = recording.parse_lines(lines)
        self.assertEqual(len(rec.segments), 2)
        self.assertTrue(any("truncated" in w for w in rec.warnings))
        self.assertIsNone(rec.end)

    def test_bad_line_in_the_middle_is_an_error(self):
        lines = self.lines()
        lines.insert(2, "{not json")
        with self.assertRaisesRegex(RecordingError, "not JSON"):
            recording.parse_lines(lines)

    def test_taint_and_unknown_lines(self):
        lines = self.lines()
        lines.insert(2, '{"t":"taint","reason":"w"}')
        lines.insert(3, '{"t":"future","x":1}')
        rec = recording.parse_lines(lines)
        self.assertTrue(rec.tainted)
        self.assertTrue(any("unknown line type" in w for w in rec.warnings))
        self.assertEqual(recording.serialize(rec), lines)


class SignatureCompare(unittest.TestCase):
    def test_equal(self):
        self.assertIsNone(first_diff(sig(5, 1, 2, 0x00100020, 1), sig(5, 1, 2, 0x00100020, 1)))

    def test_order_is_scene_step_next_cur_aux(self):
        a = sig(4, 1, 2, 3, 4)
        self.assertEqual(first_diff(a, sig(5, 9, 9, 9, 9)), "scene")
        self.assertEqual(first_diff(a, sig(4, 9, 9, 9, 9)), "step")
        self.assertEqual(first_diff(a, sig(4, 1, 9, 9, 9)), "next")
        self.assertEqual(first_diff(a, sig(4, 1, 2, 9, 9)), "cur")
        self.assertEqual(first_diff(a, sig(4, 1, 2, 3, 9)), "aux")

    def test_dict_order_does_not_matter(self):
        a = sig(4, 1, 2, 3, 4)
        b = dict(reversed(list(sig(4, 1, 2, 3, 9).items())))
        self.assertEqual(list(b)[0], "aux")
        self.assertEqual(first_diff(a, b), "aux")

    def test_case_is_ignored(self):
        self.assertIsNone(first_diff({**sig(), "cur": "00AB00CD"}, {**sig(), "cur": "00ab00cd"}))

    def test_extra_keys_come_after_the_known_ones(self):
        a = {**sig(4), "zz": "1", "aa": "1"}
        b = {**sig(4, aux=1), "zz": "2", "aa": "2"}
        self.assertEqual(first_diff(a, b), "aux")
        b = {**sig(4), "zz": "2", "aa": "2"}
        self.assertEqual(first_diff(a, b), "aa")

    def test_missing_key_differs(self):
        a = sig(4)
        b = dict(a)
        del b["next"]
        self.assertEqual(first_diff(a, b), "next")

    def test_make_sig_widths(self):
        self.assertEqual(sig(0x12, 0x3F, 0, 0x00450067, 2),
                         {"scene": "0012", "step": "003F", "next": "0000", "cur": "00450067", "aux": "02"})


class CompareRecordings(unittest.TestCase):
    def test_polls_spread_and_divergence(self):
        a, _ = make_rec([(sig(4), "0000", 10), (sig(5), "1000", 4), (sig(6), "0000", 7)])
        b, _ = make_rec([(sig(4), "0000", 12), (sig(5), "1000", 4), (sig(7), "0000", 7)])
        diffs = recording.compare(a, b)
        self.assertEqual([(d.seg, d.what) for d in diffs], [(0, "polls"), (2, "sig")])
        self.assertIn("scene", diffs[1].detail)

    def test_sig_runs_ignore_merged_segments(self):
        player, _ = make_rec([(sig(4), "0000", 10), (sig(4), "0000", 5), (sig(4), "1000", 3), (sig(5), "0000", 7)])
        record, _ = make_rec([(sig(4), "0000", 15), (sig(4), "1000", 3), (sig(5), "0000", 7)])
        self.assertEqual(recording.sig_runs(player), recording.sig_runs(record))
        self.assertEqual([n for _, n in recording.sig_runs(record)], [18, 7])

    def test_input_divergence(self):
        a, _ = make_rec([(sig(4), "0000", 10), (sig(4), "1000", 4)])
        b, _ = make_rec([(sig(4), "0000", 10), (sig(4), "2000", 4)])
        self.assertEqual(recording.compare(a, b)[0].what, "input")


if __name__ == "__main__":
    unittest.main()
