"""Captures (PPM -> PNG), the sweep baseline compare, and the coverage trend file."""

from __future__ import annotations

import json
import struct
import unittest
import zlib

from _common import Scratch

from ogretest import cover, shots, sweep


def ppm(w, h, fill):
    return b"P6\n# comment\n%d %d\n255\n" % (w, h) + bytes(fill) * (w * h)


class Shots(unittest.TestCase):
    def test_keep_first_frame_as_png(self):
        with Scratch() as d:
            (d / "mark-1.12.ppm").write_bytes(ppm(4, 2, (255, 0, 0)))
            (d / "mark-1.9.ppm").write_bytes(ppm(4, 2, (0, 255, 0)))
            (d / "shot-a.3.ppm").write_bytes(ppm(2, 2, (0, 0, 255)))
            written = shots.convert_dir(d)
            self.assertEqual(sorted(p.name for p in written), ["mark-1.png", "shot-a.png"])
            self.assertEqual(list(d.glob("*.ppm")), [])
            data = (d / "mark-1.png").read_bytes()
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
            w, h = struct.unpack(">II", data[16:24])
            self.assertEqual((w, h), (4, 2))
            idat = data[data.index(b"IDAT") + 4:data.index(b"IEND") - 8]
            raw = zlib.decompress(idat)
            self.assertEqual(raw[:4], b"\x00\x00\xff\x00")   # filter byte, then the green present 9

    def test_bad_ppm_is_skipped(self):
        with Scratch() as d:
            (d / "x.1.ppm").write_bytes(b"P3\n1 1\n255\n0 0 0\n")
            self.assertEqual(shots.convert_dir(d), [])


class Sweep(unittest.TestCase):
    def test_scene_names_from_the_source(self):
        names = sweep.scene_names()
        self.assertEqual(names.get(0x04), "title")
        self.assertEqual(names.get(0x02), "new-game")

    def test_ids(self):
        self.assertEqual(sweep.scene_ids(), list(range(1, 25)))

    def test_compare_against_baseline(self):
        base = {"commit": "abc", "utc": "t", "speed": 4, "exit_after_ms": 12000,
                "scenes": {"0x04": {"verdict": "pass"}, "0x07": {"verdict": "crash"}, "0x18": {"verdict": "fail"}}}
        cur = {"0x04": {"verdict": "crash", "problems": {"crashes": 1}, "check": "FAIL: 1 problem line(s)"},
               "0x07": {"verdict": "crash"}, "0x18": {"verdict": "pass"}, "0x05": {"verdict": "unreached"}}
        results, lines = sweep.compare(cur, base, {"speed": 8, "exit_after_ms": 12000})
        by = {r.name.split()[0]: r for r in results}
        self.assertEqual(by["scene-0x04"].status, "fail")
        self.assertIn("regressed: crash (baseline: pass)", by["scene-0x04"].message)
        self.assertEqual(by["scene-0x07"].status, "pass")
        self.assertIn("improved", by["scene-0x18"].message)
        self.assertIn("no baseline entry", by["scene-0x05"].message)
        self.assertIn("1 regressed, 1 improved", "\n".join(lines))
        self.assertIn("speed=4", "\n".join(lines))
        self.assertEqual(lines[-1], sweep.CAVEAT)
        self.assertIn("rule 9", sweep.CAVEAT)

    def test_no_baseline(self):
        results, lines = sweep.compare({"0x04": {"verdict": "pass"}, "0x02": {"verdict": "crash"},
                                        "0x03": {"verdict": "fail"}, "0x05": {"verdict": "unreached"}}, None)
        by = {r.name.split()[0]: r.status for r in results}
        self.assertEqual(by, {"scene-0x02": "fail", "scene-0x03": "fail", "scene-0x04": "pass",
                              "scene-0x05": "pass"})
        self.assertTrue(any("sweep --baseline" in ln for ln in lines))


class CoverTrend(unittest.TestCase):
    def test_one_line_per_build_and_route(self):
        with Scratch() as d:
            t = d / "trend.jsonl"
            self.assertEqual(cover.append_trend({"exe_sha256": "a", "route": "boot-30s", "pct": 1.0}, t), "added")
            self.assertEqual(cover.append_trend({"exe_sha256": "b", "route": "boot-30s", "pct": 2.0}, t), "added")
            self.assertEqual(cover.append_trend({"exe_sha256": "a", "route": "boot-30s", "pct": 3.0}, t), "replaced")
            self.assertEqual(cover.append_trend({"exe_sha256": "a", "route": "replay:x", "pct": 4.0}, t), "added")
            rows = [json.loads(x) for x in t.read_text().splitlines()]
            self.assertEqual([(r["exe_sha256"], r["pct"]) for r in rows], [("b", 2.0), ("a", 3.0), ("a", 4.0)])


if __name__ == "__main__":
    unittest.main()
