"""The replay rule, driven by fake poll sources.

The C++ player must produce the same applied inputs and the same `[replay]`
lines as this model for the same live signature sequence.
"""

from __future__ import annotations

import unittest

from _common import make_rec, sig

from ogretest import replay_model as rm
from ogretest.replay_model import MISMATCH, OK, ReactiveGame, ReplayModel, expand, run, timeline

BOOT = [(sig(9), 30), (sig(0xA), 25)]


def segments_applied(result):
    """[(seg, b, polls)] from the model's applied inputs."""
    return [(s, b, n) for s, b, _x, _y, n in result.inputs_by_segment()]


def recorded(rec):
    return [(s.i, s.b, s.polls) for s in rec.segments]


class FaithfulTimeline(unittest.TestCase):
    def setUp(self):
        self.rec, _ = make_rec([
            (sig(4), "0000", 40),            # title, idle
            (sig(4), "1000", 3),             # Start, same state: counted
            (sig(4), "0000", 12),            # idle until the scene changes
            (sig(0x12), "0000", 20),         # load game
            (sig(0x12), "8000", 2),          # A
            (sig(0x12), "0000", 30),
            (sig(5, cur=0x00400030), "0000", 15),   # the map
            (sig(5, cur=0x00400030), "0800", 6, 0.5, -1.0),   # stick and D-pad up
        ])

    def run_with_boot(self, boot):
        model = ReplayModel(self.rec)
        return run(model, timeline(self.rec, boot=boot, tail=self.rec.segments[-1].sig, tail_polls=3))

    def test_applies_exactly_the_recorded_inputs(self):
        r = self.run_with_boot(BOOT)
        self.assertEqual(r.status, OK)
        self.assertEqual(segments_applied(r), recorded(self.rec))
        self.assertEqual(r.lines[-1], f"[replay] ok segments=8 polls={self.rec.total_polls()}")

    def test_boot_offset_does_not_change_the_inputs(self):
        a = self.run_with_boot([(sig(9), 30)])
        b = self.run_with_boot([(sig(9), 47), (sig(0xA), 3)])
        self.assertEqual(segments_applied(a), segments_applied(b))
        self.assertEqual(a.applied[30:], b.applied[50:])

    def test_idle_before_segment_zero(self):
        r = self.run_with_boot(BOOT)
        self.assertTrue(all(x[:3] == rm.IDLE and x[3] == -1 for x in r.applied[:55]))
        self.assertEqual(r.applied[55][3], 0)

    def test_stick_values_pass_through(self):
        r = self.run_with_boot(BOOT)
        last = [a for a in r.applied if a[3] == 7]
        self.assertEqual({(b, x, y) for b, x, y, _ in last}, {("0800", 0.5, -1.0)})

    def test_lines(self):
        r = self.run_with_boot(BOOT)
        self.assertEqual(r.lines[0], "[replay] start segments=8 file=<recording>")
        progress = [ln for ln in r.lines if ln.startswith("[replay] progress")]
        self.assertEqual(progress, [f"[replay] progress seg={i}/8" for i in range(8)])


class Counted(unittest.TestCase):
    def test_counted_segments_are_exact_even_when_the_state_stays(self):
        rec, _ = make_rec([(sig(4), "0000", 5), (sig(4), "1000", 2), (sig(4), "0000", 9)])
        r = run(ReplayModel(rec), expand([(sig(4), 100)]))
        self.assertEqual(r.status, OK)
        self.assertEqual(segments_applied(r), [(0, "0000", 5), (1, "1000", 2), (2, "0000", 9)])

    def test_signature_change_inside_a_counted_segment_is_a_mismatch(self):
        # Segment 1 is counted: segment 2 has the same signature.
        rec, _ = make_rec([(sig(4), "0000", 5), (sig(4), "1000", 10), (sig(4), "0000", 3)])
        live = expand([(sig(4), 5 + 6), (sig(5), 50)])
        r = run(ReplayModel(rec), live)
        self.assertEqual(r.status, MISMATCH)
        m = r.mismatch
        self.assertEqual((m.seg, m.kind, m.key, m.expected, m.live, m.held, m.polls),
                         (1, "sig", "scene", "0004", "0005", 6, 10))
        self.assertEqual(r.lines[-1], "[replay] MISMATCH seg=1 kind=sig key=scene expected=0004 live=0005 "
                                      "held=6 polls=10")

    def test_first_differing_key_is_reported(self):
        rec, _ = make_rec([(sig(5, cur=0x10), "0000", 5), (sig(5, cur=0x10), "0100", 5)])
        r = run(ReplayModel(rec), expand([(sig(5, cur=0x10), 7), (sig(5, cur=0x11, aux=1), 10)]))
        self.assertEqual((r.mismatch.key, r.mismatch.expected, r.mismatch.live), ("cur", "00000010", "00000011"))


class Waiting(unittest.TestCase):
    def setUp(self):
        self.rec, _ = make_rec([(sig(4), "1000", 10), (sig(0x12), "0000", 5)])

    def test_early_arrival_is_accepted(self):
        r = run(ReplayModel(self.rec), expand([(sig(4), 6), (sig(0x12), 20)]))
        self.assertEqual(r.status, OK)
        self.assertEqual(segments_applied(r), [(0, "1000", 6), (1, "0000", 5)])

    def test_late_arrival_holds_the_input(self):
        r = run(ReplayModel(self.rec, wait_bound=100), expand([(sig(4), 60), (sig(0x12), 20)]))
        self.assertEqual(r.status, OK)
        self.assertEqual(segments_applied(r), [(0, "1000", 60), (1, "0000", 5)])

    def test_transient_values_are_allowed_while_waiting(self):
        live = expand([(sig(4), 3), (sig(0), 4), (sig(4, step=1), 2), (sig(0x12), 20)])
        r = run(ReplayModel(self.rec), live)
        self.assertEqual(r.status, OK)

    def test_the_first_poll_of_a_new_signature_belongs_to_the_new_segment(self):
        rec, _ = make_rec([(sig(4), "0000", 10), (sig(0x12), "8000", 4)])
        r = run(ReplayModel(rec), expand([(sig(4), 10), (sig(0x12), 10)]))
        self.assertEqual(r.applied[9], ("0000", 0.0, 0.0, 0))
        self.assertEqual(r.applied[10], ("8000", 0.0, 0.0, 1))
        self.assertEqual(segments_applied(r), [(0, "0000", 10), (1, "8000", 4)])

    def test_timeout(self):
        r = run(ReplayModel(self.rec, wait_bound=50), expand([(sig(4), 1000)]))
        self.assertEqual(r.status, MISMATCH)
        m = r.mismatch
        self.assertEqual((m.seg, m.kind, m.key, m.expected, m.live), (0, "timeout", "scene", "0012", "0004"))
        self.assertEqual(m.held, 10 + 50 + 1)
        self.assertEqual(r.polls, 10 + 50 + 2)

    def test_timeout_before_segment_zero(self):
        r = run(ReplayModel(self.rec, wait_bound=20), expand([(sig(9), 100)]))
        self.assertEqual(r.status, MISMATCH)
        m = r.mismatch
        self.assertEqual((m.seg, m.kind, m.expected, m.live, m.held, m.polls), (0, "timeout", "0004", "0009", 21, 0))
        self.assertEqual(r.polls, 21)
        self.assertTrue(all(a[3] == -1 for a in r.applied))


class SkipAhead(unittest.TestCase):
    def test_passive_transient_segments_are_skipped(self):
        # The recording saw 0x0F and 0x10 for a few polls with no input change;
        # this run goes from 0x04 straight to 0x12.
        rec, _ = make_rec([(sig(4), "0000", 10), (sig(0xF), "0000", 2), (sig(0x10), "0000", 1),
                           (sig(0x12), "8000", 5)])
        r = run(ReplayModel(rec), expand([(sig(4), 12), (sig(0x12), 20)]))
        self.assertEqual(r.status, OK)
        self.assertEqual(segments_applied(r), [(0, "0000", 12), (3, "8000", 5)])
        self.assertIn("[replay] progress seg=3/4", r.lines)

    def test_a_skipped_segment_with_other_input_blocks_the_skip(self):
        rec, _ = make_rec([(sig(4), "0000", 10), (sig(0xF), "1000", 2), (sig(0x12), "8000", 5)])
        r = run(ReplayModel(rec, wait_bound=30), expand([(sig(4), 12), (sig(0x12), 100)]))
        self.assertEqual(r.status, MISMATCH)
        self.assertEqual((r.mismatch.kind, r.mismatch.expected, r.mismatch.live), ("timeout", "000F", "0012"))

    def test_skip_reaches_at_most_eight_segments_ahead(self):
        trans = [(sig(0x20 + k), "0000", 1) for k in range(8)]          # segments 1..8
        rec, _ = make_rec([(sig(4), "0000", 3)] + trans + [(sig(0x12), "8000", 2)])   # target is 9 = i+9
        r = run(ReplayModel(rec, wait_bound=20), expand([(sig(4), 3), (sig(0x12), 100)]))
        self.assertEqual(r.status, MISMATCH)
        rec2, _ = make_rec([(sig(4), "0000", 3)] + trans[:7] + [(sig(0x12), "8000", 2)])  # target is 8 = i+8
        r2 = run(ReplayModel(rec2, wait_bound=20), expand([(sig(4), 3), (sig(0x12), 100)]))
        self.assertEqual(r2.status, OK)


class LastSegment(unittest.TestCase):
    def test_done_after_the_recorded_polls_then_idle(self):
        rec, _ = make_rec([(sig(4), "0000", 2), (sig(5), "4000", 3)])
        model = ReplayModel(rec)
        out = [model.poll(s) for s in expand([(sig(4), 2), (sig(5), 6)])]
        self.assertEqual([o.b for o in out[:6]], ["0000", "0000", "4000", "4000", "4000", "0000"])
        self.assertEqual(model.status, OK)
        self.assertEqual(out[5].lines, ["[replay] ok segments=2 polls=5"])
        self.assertEqual(model.poll(sig(5)).lines, [])      # after the end: idle, silent

    def test_a_single_segment_recording(self):
        rec, _ = make_rec([(sig(4), "0000", 4)])
        r = run(ReplayModel(rec), expand([(sig(9), 3), (sig(4), 10)]))
        self.assertEqual(r.status, OK)
        self.assertEqual(segments_applied(r), [(0, "0000", 4)])

    def test_the_last_segment_is_checked_like_a_counted_one(self):
        rec, _ = make_rec([(sig(4), "0000", 2), (sig(5), "0000", 10)])
        r = run(ReplayModel(rec), expand([(sig(4), 2), (sig(5), 3), (sig(6), 10)]))
        self.assertEqual((r.mismatch.seg, r.mismatch.kind, r.mismatch.held), (1, "sig", 3))


class Marks(unittest.TestCase):
    def rec(self, probe):
        return make_rec([(sig(4), "0000", 5), (sig(5), "0000", 8)],
                        marks=[{"n": 1, "note": "map", "seg": 1, "polls_in_seg": 3, "sig": sig(5),
                                "probe": probe}])[0]

    def test_mark_line_at_its_poll(self):
        model = ReplayModel(self.rec({}))
        out = [model.poll(s) for s in expand([(sig(4), 5), (sig(5), 9)])]
        hits = [k for k, o in enumerate(out) if "[replay] mark n=1 seg=1" in o.lines]
        self.assertEqual(hits, [5 + 3])     # the 4th poll of segment 1 (held 3 before the increment)

    def test_probe_match(self):
        model = ReplayModel(self.rec({"army": "DEADBEEF"}), probe_reader=lambda m: {"army": "deadbeef"})
        r = run(model, expand([(sig(4), 5), (sig(5), 9)]))
        self.assertEqual(r.status, OK)

    def test_unknown_probe_is_skipped(self):
        model = ReplayModel(self.rec({"future_probe": "12345678"}), probe_reader=lambda m: {"army": "0"})
        self.assertEqual(run(model, expand([(sig(4), 5), (sig(5), 9)])).status, OK)

    def test_probes_are_compared_in_recorded_order(self):
        model = ReplayModel(self.rec({"mission_cursor": "00000001", "army": "DEADBEEF"}),
                            probe_reader=lambda m: {"army": "0BADF00D", "mission_cursor": "00000002"})
        r = run(model, expand([(sig(4), 5), (sig(5), 9)]))
        self.assertEqual(r.mismatch.key, "mission_cursor")

    def test_probe_mismatch(self):
        model = ReplayModel(self.rec({"army": "DEADBEEF", "mission_cursor": "00000001"}),
                            probe_reader=lambda m: {"army": "DEADBEEF", "mission_cursor": "00000002"})
        r = run(model, expand([(sig(4), 5), (sig(5), 9)]))
        self.assertEqual(r.status, MISMATCH)
        self.assertEqual(r.applied[-1], ("0000", 0.0, 0.0, 1))    # the mark's poll keeps the segment input
        m = r.mismatch
        self.assertEqual((m.seg, m.kind, m.key, m.expected, m.live, m.held), (1, "probe", "mission_cursor",
                                                                              "00000001", "00000002", 3))
        self.assertEqual(r.lines[-2:], ["[replay] mark n=1 seg=1",
                                        "[replay] MISMATCH seg=1 kind=probe key=mission_cursor expected=00000001 "
                                        "live=00000002 held=3 polls=8"])


class MarksAtLeave(unittest.TestCase):
    """Round 2: a mark step 4 did not reach is checked when the player leaves
    its segment, with held = polls applied there; each mark is checked once."""

    def probe(self, value):
        return lambda m: {"army": value}

    def test_counted_advance_checks_a_mark_at_the_segment_end(self):
        rec, _ = make_rec([(sig(4), "0000", 5), (sig(4), "1000", 3), (sig(4), "0000", 4)],
                          marks=[{"n": 1, "seg": 1, "polls_in_seg": 3, "probe": {"army": "0000000A"}}])
        model = ReplayModel(rec, probe_reader=self.probe("0000000A"))
        out = [model.poll(sig(4)) for _ in range(5 + 3 + 1)]
        self.assertEqual(out[8].lines, ["[replay] mark n=1 seg=1", "[replay] progress seg=2/3"])

    def test_leave_time_probe_difference(self):
        rec, _ = make_rec([(sig(4), "0000", 5), (sig(4), "1000", 3), (sig(4), "0000", 4)],
                          marks=[{"n": 1, "seg": 1, "polls_in_seg": 3, "probe": {"army": "0000000A"}}])
        r = run(ReplayModel(rec, probe_reader=self.probe("0000000B")), expand([(sig(4), 20)]))
        m = r.mismatch
        self.assertEqual((m.seg, m.kind, m.key, m.held, m.polls), (1, "probe", "army", 3, 3))
        self.assertEqual(r.applied[-1], ("0000", 0.0, 0.0, -1))     # the leave poll applies no input
        self.assertEqual(r.lines[-2], "[replay] mark n=1 seg=1")

    def test_waiting_advance_and_ok_check_pending_marks(self):
        rec, _ = make_rec([(sig(4), "0000", 10), (sig(5), "0000", 4)],
                          marks=[{"n": 1, "seg": 0, "polls_in_seg": 9}, {"n": 2, "seg": 1, "polls_in_seg": 3}])
        # This run arrives early: segment 0 gets 6 polls, so mark 1 is checked at the advance.
        r = run(ReplayModel(rec), expand([(sig(4), 6), (sig(5), 10)]))
        self.assertEqual(r.status, OK)
        self.assertEqual([ln for ln in r.lines if "mark" in ln or "progress seg=1" in ln],
                         ["[replay] mark n=1 seg=0", "[replay] progress seg=1/2", "[replay] mark n=2 seg=1"])

    def test_skip_ahead_checks_marks_of_skipped_segments_with_the_left_segment(self):
        rec, _ = make_rec([(sig(4), "0000", 10), (sig(0xF), "0000", 2), (sig(0x12), "8000", 5)],
                          marks=[{"n": 1, "seg": 1, "polls_in_seg": 1}])
        r = run(ReplayModel(rec), expand([(sig(4), 12), (sig(0x12), 10)]))
        self.assertEqual(r.status, OK)
        k = r.lines.index("[replay] mark n=1 seg=0")
        self.assertEqual(r.lines[k + 1], "[replay] progress seg=2/3")

    def test_each_mark_is_checked_once(self):
        rec, _ = make_rec([(sig(4), "0000", 5), (sig(4), "1000", 3), (sig(4), "0000", 4)],
                          marks=[{"n": 1, "seg": 1, "polls_in_seg": 1}])
        r = run(ReplayModel(rec), expand([(sig(4), 20)]))
        self.assertEqual(sum("[replay] mark" in ln for ln in r.lines), 1)


class ReactiveFakeGame(unittest.TestCase):
    """The replay drives a game that only moves when it gets the right input."""

    def script(self):
        return [(sig(9), None, 20),                    # boot
                (sig(4), ("1000", 0, 0), 3),           # title: Start for 3 polls
                (sig(0x12), ("8000", 0, 0), 2),        # load game: A for 2 polls
                (sig(5), None, 10**9)]                 # the map

    def recording(self, start_button="1000"):
        return make_rec([(sig(4), "0000", 10), (sig(4), start_button, 3), (sig(0x12), "0000", 4),
                         (sig(0x12), "8000", 2), (sig(5), "0000", 20)])[0]

    def test_replay_reaches_the_map(self):
        r = rm.run_reactive(ReplayModel(self.recording()), ReactiveGame(self.script()))
        self.assertEqual(r.status, OK)

    def test_an_edited_button_fails_and_names_the_word(self):
        # The L1 exit check: one edited button must fail and name the first word that differs.
        r = rm.run_reactive(ReplayModel(self.recording(start_button="2000"), wait_bound=60),
                            ReactiveGame(self.script()))
        self.assertEqual(r.status, MISMATCH)
        self.assertEqual((r.mismatch.kind, r.mismatch.key, r.mismatch.expected, r.mismatch.live),
                         ("timeout", "scene", "0012", "0004"))


class Empty(unittest.TestCase):
    def test_empty_recording_is_ok_at_once(self):
        rec, _ = make_rec([])
        r = run(ReplayModel(rec), expand([(sig(9), 5)]))
        self.assertEqual((r.status, r.polls), (OK, 1))
        self.assertEqual(r.lines[-1], "[replay] ok segments=0 polls=0")


if __name__ == "__main__":
    unittest.main()
