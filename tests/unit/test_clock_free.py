"""The replay path reads no clock (spec: "Replay input is data, never a timer").

`app/src/input_record.cpp` holds the recorder and the player. Anything that
needs wall time (session folder names, UTC) belongs in another file. This test
fails when the file names a clock function; it is skipped until the file exists.
"""

from __future__ import annotations

import re
import unittest

from _common import ROOT

SOURCE = ROOT / "app" / "src" / "input_record.cpp"
CLOCKS = [
    r"SDL_GetTicks\w*",
    r"SDL_GetPerformance\w*",
    r"std::chrono",
    r"\bchrono::",
    r"(?<![\w.>:])time\s*\(",
    r"(?<![\w.>:])clock\s*\(",
    r"\bclock_gettime\b",
    r"\bgettimeofday\b",
    r"\bGetTickCount\w*",
    r"\bQueryPerformance\w*",
    r"\btimeGetTime\b",
    r"\bGetSystemTime\w*",
    r"ultramodern::\w*time\w*",
    r"\btime_since_start\b",
]


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return re.sub(r'"(?:\\.|[^"\\\n])*"', '""', text)


class ClockFree(unittest.TestCase):
    def test_input_record_reads_no_clock(self):
        if not SOURCE.is_file():
            self.skipTest(f"{SOURCE.relative_to(ROOT).as_posix()} does not exist yet")
        code = strip_comments(SOURCE.read_text(encoding="utf-8", errors="replace"))
        hits = []
        for n, line in enumerate(code.splitlines(), start=1):
            for pat in CLOCKS:
                if re.search(pat, line):
                    hits.append(f"line {n}: {line.strip()}  [{pat}]")
        self.assertEqual(hits, [], "input_record.cpp reads a clock:\n" + "\n".join(hits))

    def test_the_patterns_catch_the_listed_calls(self):
        sample = strip_comments("auto t = SDL_GetTicks64();\nauto c = std::chrono::steady_clock::now();\n"
                                "time_t x = time(nullptr);\nclock_t y = clock();\nGetTickCount64();\n"
                                "QueryPerformanceCounter(&q);\n// SDL_GetTicks in a comment\n"
                                "const char* s = \"time(\";\nint runtime(int);\nfoo.time(1);\n")
        found = [n for n, ln in enumerate(sample.splitlines(), 1) if any(re.search(p, ln) for p in CLOCKS)]
        self.assertEqual(found, [1, 2, 3, 4, 5, 6])


if __name__ == "__main__":
    unittest.main()
