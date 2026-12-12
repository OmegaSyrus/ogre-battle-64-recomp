"""The manifest format (tests/manifests/<name>.toml)."""

from __future__ import annotations

import unittest

from _common import ROOT, Scratch

from ogretest import manifest
from ogretest.manifest import Manifest, ManifestError


class Format(unittest.TestCase):
    def test_round_trip(self):
        m = Manifest(name="load-game-to-map", recording="tests/recordings/load-game-to-map/recording.jsonl",
                     save="tests/recordings/load-game-to-map/start.sav", sets=["smoke"], xfail=True,
                     note='quotes " and back\\slash', source="C:\\Users\\x\\sessions\\a", until="bookmark:2",
                     wait_polls=900, hang_s=45.5, timeout_s=600.0, expect="MISMATCH seg=3")
        text = manifest.dumps(m)
        back = manifest.loads(text)
        for f in ("name", "recording", "save", "sets", "xfail", "note", "source", "until", "wait_polls",
                  "hang_s", "timeout_s", "expect", "renderer"):
            self.assertEqual(getattr(back, f), getattr(m, f), f)
        self.assertNotIn("save_name", text)
        self.assertTrue(text.startswith("# ogretest manifest"))

    def test_paths(self):
        m = manifest.loads('name = "a"\nrecording = "tests/recordings/a/recording.jsonl"\n'
                           'save_name = "suspend-mission1.sav"\n')
        self.assertEqual(m.recording_path(), ROOT / "tests/recordings/a/recording.jsonl")
        self.assertEqual(m.save_path().name, "suspend-mission1.sav")

    def test_required_keys(self):
        with self.assertRaisesRegex(ManifestError, "'recording' is required"):
            manifest.loads('name = "a"\n')

    def test_unknown_key(self):
        with self.assertRaisesRegex(ManifestError, "unknown key"):
            manifest.loads('name = "a"\nrecording = "r"\nspeeed = 4\n')

    def test_sets(self):
        with self.assertRaisesRegex(ManifestError, "unknown set"):
            manifest.loads('name = "a"\nrecording = "r"\nsets = ["weekly"]\n')
        m = manifest.loads('name = "a"\nrecording = "r"\nsets = ["smoke"]\n')
        self.assertTrue(m.in_set("smoke") and m.in_set("all") and m.in_set("nightly"))
        m = manifest.loads('name = "a"\nrecording = "r"\n')
        self.assertFalse(m.in_set("smoke"))
        self.assertTrue(m.in_set("all"))

    def test_dl(self):
        m = manifest.loads('name = "a"\nrecording = "r"\ndl = "strict"\n')
        self.assertEqual(m.dl, "strict")
        self.assertIn('dl = "strict"', manifest.dumps(m))
        self.assertNotIn("dl =", manifest.dumps(manifest.loads('name = "a"\nrecording = "r"\n')))
        with self.assertRaisesRegex(ManifestError, "dl must be"):
            manifest.loads('name = "a"\nrecording = "r"\ndl = "loose"\n')

    def test_renderer(self):
        with self.assertRaisesRegex(ManifestError, "renderer"):
            manifest.loads('name = "a"\nrecording = "r"\nrenderer = "vulkan"\n')

    def test_bad_toml(self):
        with self.assertRaises(ManifestError):
            manifest.loads('name = "a\n')

    def test_load_all(self):
        with Scratch() as d:
            (d / "b.toml").write_text('name = "b"\nrecording = "r"\n', encoding="utf-8")
            (d / "a.toml").write_text('name = "a"\nrecording = "r"\n', encoding="utf-8")
            self.assertEqual([m.name for m in manifest.load_all(d)], ["a", "b"])

    def test_committed_manifests_parse(self):
        for m in manifest.load_all():
            self.assertTrue(m.name)


if __name__ == "__main__":
    unittest.main()
