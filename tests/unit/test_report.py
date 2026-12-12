"""junit.xml is valid XML with the right counts; summary.txt names the failure."""

from __future__ import annotations

import unittest
import xml.etree.ElementTree as ET

from _common import Scratch

from ogretest import report
from ogretest.report import TestResult


def sample():
    return [
        TestResult(name="title-to-map", status="pass", kind="ok", message="ok segments=8 polls=200",
                   duration_s=12.5),
        TestResult(name="cursor-route", status="fail", kind="mismatch", mismatch_kind="sig", seg=17,
                   key="cur", expected="00400030", live="00400031", held=12, polls=40, duration_s=30.0,
                   run_dir="debug/out/test-runs/x/cursor-route",
                   replay_cmd="python tools/ogretest.py replay cursor-route",
                   details=["segment 17 expects scene=0005 ...", "bad \x01 byte"]),
        TestResult(name="crashy", status="fail", kind="crash", message="the game exited with code 3221225477",
                   exit_code=3221225477),
        TestResult(name="known-bug", status="xfail", kind="mismatch", mismatch_kind="timeout", seg=3,
                   key="scene", expected="0012", live="0004", held=1900, polls=99),
        TestResult(name="fixed-bug", status="xpass", kind="ok"),
        TestResult(name="needs-rom", status="skip", kind="skip", message="ROM not found at assets/ogre64.z64"),
        TestResult(name="bad-manifest", status="error", kind="manifest", message="unknown key"),
    ]


class Junit(unittest.TestCase):
    def test_valid_xml_and_counts(self):
        text = report.junit_xml(sample(), "all")
        root = ET.fromstring(text.encode("utf-8"))
        self.assertEqual(root.tag, "testsuites")
        self.assertEqual(root.get("tests"), "7")
        self.assertEqual(root.get("failures"), "3")     # fail, fail, xpass
        self.assertEqual(root.get("errors"), "1")
        self.assertEqual(root.get("skipped"), "1")
        cases = root.findall("./testsuite/testcase")
        self.assertEqual(len(cases), 7)
        by = {c.get("name"): c for c in cases}
        self.assertIsNotNone(by["cursor-route"].find("failure"))
        self.assertIn("seg=17", by["cursor-route"].find("failure").get("message"))
        self.assertIsNotNone(by["needs-rom"].find("skipped"))
        self.assertIsNotNone(by["bad-manifest"].find("error"))
        self.assertIsNone(by["known-bug"].find("failure"))
        self.assertIsNotNone(by["fixed-bug"].find("failure"))
        self.assertNotIn("\x01", text)

    def test_empty(self):
        root = ET.fromstring(report.junit_xml([], "smoke").encode("utf-8"))
        self.assertEqual(root.get("tests"), "0")


class Summary(unittest.TestCase):
    def test_names_segment_key_values_and_command(self):
        text = report.summary_text(sample(), "all")
        self.assertIn("segment: 17 (held 12 of 40 polls)", text)
        self.assertIn("first differing key: cur  expected=00400030  live=00400031", text)
        self.assertIn("replay locally: python tools/ogretest.py replay cursor-route", text)
        self.assertIn("exit code: 3221225477 (0xC0000005)", text)
        self.assertTrue(text.splitlines()[0].startswith("ogretest all: 1 pass, 2 fail, 1 xfail, 1 xpass, 1 skip, 1 error"))

    def test_write(self):
        with Scratch() as d:
            junit, summary = report.write(d, sample(), "smoke", extra=["sweep: note"])
            ET.parse(junit)
            self.assertIn("sweep: note", summary.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
