"""Test results and the two reports: `junit.xml` and `summary.txt`.

Statuses:

- `pass`   the replay ended with `[replay] ok` (or the check passed).
- `fail`   a mismatch, a hang, a timeout, a crash, or a changed source save.
- `xfail`  an xfail test failed, which is what it is for.
- `xpass`  an xfail test passed: the bug no longer reproduces. Counted as a failure.
- `skip`   a prerequisite (ROM, save, executable) is missing.
- `error`  the harness could not run the test (a bad manifest or recording).

`summary.txt` names, for each failure, the segment, the first differing key
with both values, and the command that replays it locally. Only these two text
files are meant for upload from a public repository; the per-test folders hold
logs, captures and memory images.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import paths

FAILING = ("fail", "xpass", "error")
_CTRL = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F]")


@dataclass
class TestResult:
    name: str
    status: str                      # pass fail xfail xpass skip error
    kind: str = ""                   # ok mismatch hang timeout crash save-changed exit skip ...
    message: str = ""
    mismatch_kind: str = ""          # sig timeout probe (from the [replay] MISMATCH line)
    seg: int | None = None
    key: str = ""
    expected: str = ""
    live: str = ""
    held: int | None = None
    polls: int | None = None
    exit_code: int | None = None
    duration_s: float = 0.0
    run_dir: str = ""
    replay_cmd: str = ""
    classname: str = "ogretest.replay"
    details: list[str] = field(default_factory=list)
    # Written as junit <properties>; the replay sets dl_match / dl_differ / dl_skipped.
    properties: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.status in FAILING

    def headline(self) -> str:
        if self.kind == "mismatch" and self.seg is not None:
            return (f"MISMATCH seg={self.seg} kind={self.mismatch_kind or '?'} key={self.key} "
                    f"expected={self.expected} live={self.live} held={self.held} polls={self.polls}")
        return self.message or self.kind

    def to_dict(self) -> dict:
        return asdict(self)


def _clean(text: str) -> str:
    return _CTRL.sub("?", text)


def junit_xml(results: list[TestResult], suite: str) -> str:
    total_time = sum(r.duration_s for r in results)
    root = ET.Element("testsuites", name="ogretest", tests=str(len(results)),
                      failures=str(sum(r.status in ("fail", "xpass") for r in results)),
                      errors=str(sum(r.status == "error" for r in results)),
                      skipped=str(sum(r.status == "skip" for r in results)),
                      time="%.3f" % total_time)
    ts = ET.SubElement(root, "testsuite", name=f"ogretest.{suite}", tests=str(len(results)),
                       failures=root.get("failures"), errors=root.get("errors"),
                       skipped=root.get("skipped"), time="%.3f" % total_time,
                       timestamp=paths.utc_iso())
    for r in results:
        tc = ET.SubElement(ts, "testcase", classname=r.classname, name=r.name, time="%.3f" % r.duration_s)
        if r.properties:
            props = ET.SubElement(tc, "properties")
            for k, v in sorted(r.properties.items()):
                ET.SubElement(props, "property", name=k, value=_clean(str(v)))
        body = "\n".join(_clean(x) for x in ([r.headline()] + r.details +
                                             ([f"replay locally: {r.replay_cmd}"] if r.replay_cmd else []) +
                                             ([f"run folder: {r.run_dir}"] if r.run_dir else [])))
        if r.status in ("fail", "xpass"):
            el = ET.SubElement(tc, "failure", type=r.kind or r.status, message=_clean(r.headline()))
            el.text = body
        elif r.status == "error":
            el = ET.SubElement(tc, "error", type=r.kind or "error", message=_clean(r.headline()))
            el.text = body
        elif r.status == "skip":
            ET.SubElement(tc, "skipped", message=_clean(r.message or "skipped"))
        else:
            out = ET.SubElement(tc, "system-out")
            out.text = body
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def summary_text(results: list[TestResult], suite: str, run_root: Path | None = None,
                 extra: list[str] | None = None) -> str:
    counts = {s: sum(r.status == s for r in results) for s in ("pass", "fail", "xfail", "xpass", "skip", "error")}
    lines = [f"ogretest {suite}: " + ", ".join(f"{n} {s}" for s, n in counts.items() if n) +
             f" ({len(results)} test(s))"]
    if run_root is not None:
        lines.append(f"run folder: {paths.rel(run_root)}")
    lines.append("")
    width = max((len(r.name) for r in results), default=4)
    for r in results:
        dl = ""
        if any(k.startswith("dl_") for k in r.properties):
            dl = "  [dl: %s match, %s differ%s]" % (
                r.properties.get("dl_match", "0"), r.properties.get("dl_differ", "0"),
                (", %s skipped" % r.properties["dl_skipped"]) if r.properties.get("dl_skipped", "0") != "0" else "")
        lines.append(f"{r.status.upper():6s} {r.name:<{width}s}  {r.headline()}  ({r.duration_s:.1f} s){dl}")
    failing = [r for r in results if r.failed]
    if failing:
        lines.append("")
        lines.append("Failures:")
        for r in failing:
            lines.append(f"- {r.name}: {r.status}, {r.kind or 'failure'}")
            if r.seg is not None:
                lines.append(f"  segment: {r.seg}" + (f" (held {r.held} of {r.polls} polls)"
                                                      if r.held is not None else ""))
            if r.key:
                lines.append(f"  first differing key: {r.key}  expected={r.expected}  live={r.live}")
            if r.exit_code is not None:
                lines.append(f"  exit code: {r.exit_code}" + (" (0x%08X)" % (r.exit_code & 0xFFFFFFFF)
                                                              if r.exit_code > 255 or r.exit_code < 0 else ""))
            for d in r.details:
                lines.append(f"  {d}")
            if r.run_dir:
                lines.append(f"  run folder: {r.run_dir}")
            if r.replay_cmd:
                lines.append(f"  replay locally: {r.replay_cmd}")
    if extra:
        lines.append("")
        lines.extend(extra)
    return "\n".join(lines) + "\n"


def write(run_root: Path, results: list[TestResult], suite: str, extra: list[str] | None = None) -> tuple[Path, Path]:
    junit = run_root / "junit.xml"
    summary = run_root / "summary.txt"
    junit.write_text(junit_xml(results, suite), encoding="utf-8")
    summary.write_text(summary_text(results, suite, run_root, extra), encoding="utf-8")
    return junit, summary
