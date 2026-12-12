"""The recording format (JSON Lines), signature comparison and trimming.

A recording is the file `OGRE_INPUT_RECORD` writes and `OGRE_INPUT_REPLAY`
reads. One JSON object per line:

    {"t":"header","format":1,"sig_version":1,...,"speed":4,"renderer":"null",...}
    {"t":"seg","i":0,"sig":{"scene":"0004",...},"b":"0000","x":0,"y":0,"polls":412}
    {"t":"mark","n":1,"note":"...","seg":17,"polls_in_seg":120,"sig":{...},"probe":{...}}
    {"t":"taint","reason":"w"}
    {"t":"dl","seg":3,"polls_after":30,"ucode":"<16 hex>","hash":"<16 hex>"}
    {"t":"end","reason":"quit","code":0,"segments":N}

A segment is one input held for `polls` input polls under one signature. It is
written when it closes, so a `mark` line (written at once) comes before the line
of the segment it sits in.

The signature keys are compared in the fixed order `SIG_KEYS`; a key outside
that list (a later `sig_version`) is compared after them in sorted order.

Each parsed line keeps its original text (`raw`), so a trimmed copy reproduces
every unchanged line byte for byte.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

SIG_KEYS = ("scene", "step", "next", "cur", "aux")
SIG_WIDTH = {"scene": 4, "step": 4, "next": 4, "cur": 8, "aux": 2}
FORMAT = 1


class RecordingError(ValueError):
    """A recording that cannot be used. The message names the line."""


def norm_sig(sig: dict[str, Any]) -> dict[str, str]:
    """Upper-case string values; the recorder writes uppercase hex already."""
    return {str(k): str(v).upper() for k, v in sig.items()}


def sig_keys_in_order(*sigs: dict[str, str]) -> list[str]:
    extra: set[str] = set()
    for s in sigs:
        extra.update(k for k in s if k not in SIG_KEYS)
    return [k for k in SIG_KEYS if any(k in s for s in sigs)] + sorted(extra)


def first_diff(expected: dict[str, str], live: dict[str, str]) -> str | None:
    """The first key, in signature order, whose values differ; None when equal.

    A key present on one side only differs (its missing value reads as "").
    """
    e, l = norm_sig(expected), norm_sig(live)
    for k in sig_keys_in_order(e, l):
        if e.get(k, "") != l.get(k, ""):
            return k
    return None


def sig_equal(a: dict[str, str], b: dict[str, str]) -> bool:
    return first_diff(a, b) is None


def format_sig(sig: dict[str, str]) -> str:
    s = norm_sig(sig)
    return " ".join("%s=%s" % (k, s[k]) for k in sig_keys_in_order(s))


@dataclass
class Segment:
    i: int
    sig: dict[str, str]
    b: str
    x: float
    y: float
    polls: int
    raw: str = ""
    lineno: int = 0

    def input_key(self) -> tuple[str, float, float]:
        return (self.b.upper(), float(self.x), float(self.y))

    def to_obj(self) -> dict[str, Any]:
        return {"t": "seg", "i": self.i, "sig": dict(self.sig), "b": self.b,
                "x": self.x, "y": self.y, "polls": self.polls}


@dataclass
class Mark:
    n: int
    seg: int
    polls_in_seg: int
    note: str = ""
    sig: dict[str, str] = field(default_factory=dict)
    probe: dict[str, str] = field(default_factory=dict)
    shot: str = ""
    raw: str = ""
    lineno: int = 0


@dataclass
class DlCheck:
    """`{"t":"dl","seg":i,"polls_after":n,"ucode":"<16 hex>","hash":"<16 hex>"}`: the
    display-list hash the headless build saw `polls_after` polls into the
    signature run that segment `seg` entered. The player compares it and prints
    `[replay] dl seg=<i> match|differ ...`; only `OGRE_REPLAY_DL=strict` turns a
    difference into a MISMATCH (`kind=dl`)."""
    seg: int
    polls_after: int
    ucode: str
    hash: str
    raw: str = ""
    lineno: int = 0


@dataclass
class Recording:
    header: dict[str, Any]
    segments: list[Segment]
    marks: list[Mark] = field(default_factory=list)
    taints: list[dict[str, Any]] = field(default_factory=list)
    end: dict[str, Any] | None = None
    path: Path | None = None
    warnings: list[str] = field(default_factory=list)
    # (kind, raw text) in file order, for writing a trimmed copy.
    lines: list[tuple[str, Any]] = field(default_factory=list)
    dls: list["DlCheck"] = field(default_factory=list)

    @property
    def speed(self) -> float | None:
        v = self.header.get("speed")
        return float(v) if isinstance(v, (int, float)) else None

    @property
    def replayable(self) -> bool:
        return bool(self.header.get("replayable", True))

    @property
    def tainted(self) -> bool:
        return bool(self.taints)

    def total_polls(self) -> int:
        return sum(s.polls for s in self.segments)

    def max_segment_polls(self) -> int:
        return max((s.polls for s in self.segments), default=0)

    def mark(self, n: int) -> Mark | None:
        for m in self.marks:
            if m.n == n:
                return m
        return None


def _hex_ok(v: Any, width: int) -> bool:
    if not isinstance(v, str) or len(v) != width:
        return False
    try:
        int(v, 16)
    except ValueError:
        return False
    return True


def _check_sig(sig: Any, where: str) -> dict[str, str]:
    if not isinstance(sig, dict):
        raise RecordingError(f"{where}: 'sig' is not an object")
    for k in SIG_KEYS:
        if k not in sig:
            raise RecordingError(f"{where}: signature has no '{k}'")
        if not _hex_ok(sig[k], SIG_WIDTH[k]):
            raise RecordingError(f"{where}: signature '{k}'={sig[k]!r} is not "
                                 f"{SIG_WIDTH[k]} hex digits")
    return norm_sig(sig)


def parse_lines(lines: Iterable[str], path: Path | None = None) -> Recording:
    """Parse recording text. Raises RecordingError on a malformed line.

    A final line that is not valid JSON (a crash during the write) is dropped
    with a warning; a bad line anywhere else is an error.
    """
    text_lines = [ln.rstrip("\r\n") for ln in lines]
    while text_lines and not text_lines[-1].strip():
        text_lines.pop()
    name = str(path) if path else "<recording>"
    header: dict[str, Any] | None = None
    segs: list[Segment] = []
    marks: list[Mark] = []
    taints: list[dict[str, Any]] = []
    dls: list[DlCheck] = []
    end: dict[str, Any] | None = None
    warnings: list[str] = []
    ordered: list[tuple[str, Any]] = []
    for idx, line in enumerate(text_lines, start=1):
        where = f"{name}:{idx}"
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as e:
            if idx == len(text_lines):
                warnings.append(f"{where}: dropped a truncated last line ({e.msg})")
                break
            raise RecordingError(f"{where}: not JSON ({e.msg})") from None
        if not isinstance(obj, dict) or "t" not in obj:
            raise RecordingError(f"{where}: no 't' field")
        t = obj["t"]
        if header is None and t != "header":
            raise RecordingError(f"{where}: the first line must be the header, got '{t}'")
        if t == "header":
            if header is not None:
                raise RecordingError(f"{where}: a second header")
            if obj.get("format") != FORMAT:
                raise RecordingError(f"{where}: format {obj.get('format')!r}, this tool reads {FORMAT}")
            header = obj
            ordered.append(("header", line))
        elif t == "seg":
            i = obj.get("i")
            if i != len(segs):
                raise RecordingError(f"{where}: segment index {i!r}, expected {len(segs)}")
            sig = _check_sig(obj.get("sig"), where)
            b = obj.get("b")
            if not _hex_ok(b, 4):
                raise RecordingError(f"{where}: 'b'={b!r} is not 4 hex digits")
            polls = obj.get("polls")
            if not isinstance(polls, int) or isinstance(polls, bool) or polls < 0:
                raise RecordingError(f"{where}: 'polls'={polls!r} is not a count")
            x, y = obj.get("x", 0), obj.get("y", 0)
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y)):
                raise RecordingError(f"{where}: 'x'/'y' are not numbers")
            seg = Segment(i=i, sig=sig, b=b.upper(), x=float(x), y=float(y), polls=polls,
                          raw=line, lineno=idx)
            segs.append(seg)
            ordered.append(("seg", seg))
        elif t == "mark":
            try:
                m = Mark(n=int(obj["n"]), seg=int(obj["seg"]), polls_in_seg=int(obj["polls_in_seg"]),
                         note=str(obj.get("note", "")), sig=norm_sig(obj.get("sig") or {}),
                         probe={str(k): str(v).upper() for k, v in (obj.get("probe") or {}).items()},
                         shot=str(obj.get("shot", "")), raw=line, lineno=idx)
            except (KeyError, TypeError, ValueError):
                raise RecordingError(f"{where}: a mark needs integer 'n', 'seg' and 'polls_in_seg'") from None
            marks.append(m)
            ordered.append(("mark", m))
        elif t == "dl":
            try:
                d = DlCheck(seg=int(obj["seg"]), polls_after=int(obj["polls_after"]),
                            ucode=str(obj["ucode"]).upper(), hash=str(obj["hash"]).upper(), raw=line, lineno=idx)
            except (KeyError, TypeError, ValueError):
                raise RecordingError(f"{where}: a dl line needs integer 'seg' and 'polls_after' and "
                                     f"'ucode'/'hash' strings") from None
            if not (_hex_ok(d.ucode, 16) and _hex_ok(d.hash, 16)):
                raise RecordingError(f"{where}: dl 'ucode'/'hash' are not 16 hex digits")
            dls.append(d)
            ordered.append(("dl", d))
        elif t == "taint":
            taints.append(obj)
            ordered.append(("taint", line))
        elif t == "end":
            end = obj
            ordered.append(("end", line))
        else:
            warnings.append(f"{where}: unknown line type '{t}' kept as is")
            ordered.append(("other", line))
    if header is None:
        raise RecordingError(f"{name}: empty recording (no header)")
    rec = Recording(header=header, segments=segs, marks=marks, taints=taints, end=end,
                    path=path, warnings=warnings, lines=ordered, dls=dls)
    for m in marks:
        if m.seg > len(segs):
            warnings.append(f"{name}:{m.lineno}: mark {m.n} sits in segment {m.seg}, "
                            f"after the last written segment {len(segs) - 1}")
    return rec


def load(path: Path | str) -> Recording:
    p = Path(path)
    with open(p, "r", encoding="utf-8", newline="") as f:
        return parse_lines(f.read().split("\n"), path=p)


def dumps_obj(obj: dict[str, Any]) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def write_lines(path: Path, lines: Iterable[str]) -> None:
    """Write a recording with LF endings; each line is flushed in order."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for line in lines:
            f.write(line.rstrip("\r\n") + "\n")


def serialize(rec: Recording) -> list[str]:
    """The recording's lines, unchanged lines kept byte for byte."""
    out: list[str] = []
    for kind, item in rec.lines:
        if kind == "seg":
            out.append(item.raw or dumps_obj(item.to_obj()))
        elif kind in ("mark", "dl"):
            out.append(item.raw)
        else:
            out.append(item)
    return out


def build(header: dict[str, Any], segments: list[dict[str, Any]],
          marks: list[dict[str, Any]] | None = None, end: dict[str, Any] | None = None) -> list[str]:
    """Lines for a synthetic recording (tests and tools). `segments` are dicts
    with sig/b/x/y/polls; indexes are filled in. Marks go before the segment
    they sit in, which is where the recorder writes them."""
    h = {"t": "header", "format": FORMAT, "sig_version": 1}
    h.update(header)
    lines = [dumps_obj(h)]
    by_seg: dict[int, list[dict[str, Any]]] = {}
    for m in marks or []:
        by_seg.setdefault(int(m["seg"]), []).append(m)
    for i, s in enumerate(segments):
        for m in by_seg.pop(i, []):
            lines.append(dumps_obj({"t": "mark", **m}))
        lines.append(dumps_obj({"t": "seg", "i": i, "sig": s["sig"], "b": s.get("b", "0000"),
                                "x": s.get("x", 0), "y": s.get("y", 0), "polls": s["polls"]}))
    for seg_i in sorted(by_seg):
        for m in by_seg[seg_i]:
            lines.append(dumps_obj({"t": "mark", **m}))
    if end is not None:
        lines.append(dumps_obj({"t": "end", **end}))
    return lines


def make_sig(scene: int | str = 0, step: int | str = 0, nxt: int | str = 0,
             cur: int | str = 0, aux: int | str = 0) -> dict[str, str]:
    """A signature from integers (or ready hex strings), padded to the key widths."""
    vals = {"scene": scene, "step": step, "next": nxt, "cur": cur, "aux": aux}
    out = {}
    for k, v in vals.items():
        out[k] = (v.upper() if isinstance(v, str) else "%0*X" % (SIG_WIDTH[k], v))
    return out


# --- trimming (promote --until bookmark:K) ----------------------------------

class TrimError(ValueError):
    pass


def trim_until_bookmark(rec: Recording, k: int) -> tuple[list[str], dict[str, Any]]:
    """Cut a recording at bookmark `k`. Returns (lines, info).

    The result keeps the header, every segment before the mark's segment, the
    mark's segment cut to the polls that reach the mark, the marks numbered up
    to `k`, and the taint lines that came before the cut. It ends with
    `{"t":"end","reason":"trimmed",...}`.

    The mark's segment keeps exactly `polls_in_seg` polls: the input the
    recording received before the bookmark. The player checks a mark that step 4
    did not reach when it leaves the segment, which for the last segment is the
    `ok` (cpp-deviations, round 2), so the cut mark is checked at the same game
    moment with `held == polls_in_seg`. Display-list checks (`dl` lines) of
    segments up to the cut are kept.
    """
    mark = rec.mark(k)
    if mark is None:
        have = ", ".join(str(m.n) for m in rec.marks) or "none"
        raise TrimError(f"no bookmark {k} in the recording (bookmarks: {have})")
    if mark.seg >= len(rec.segments):
        raise TrimError(f"bookmark {k} sits in segment {mark.seg}, which the recording never "
                        f"closed (last written segment {len(rec.segments) - 1})")
    seg = rec.segments[mark.seg]
    if mark.polls_in_seg > seg.polls:
        raise TrimError(f"bookmark {k} is at poll {mark.polls_in_seg} of segment {mark.seg}, "
                        f"which has only {seg.polls}")
    keep_polls = mark.polls_in_seg
    out: list[str] = []
    cut_done = False
    for kind, item in rec.lines:
        if kind == "header":
            out.append(item)
        elif kind == "seg":
            if item.i < mark.seg:
                out.append(item.raw)
            elif item.i == mark.seg:
                obj = json.loads(item.raw)
                obj["polls"] = keep_polls
                out.append(dumps_obj(obj))
                cut_done = True
        elif kind == "mark":
            if item.n <= k and item.seg <= mark.seg:
                out.append(item.raw)
        elif kind == "taint":
            if not cut_done:
                out.append(item)
        elif kind == "dl":
            if item.seg <= mark.seg:
                out.append(item.raw)
        # The original end line, and unknown lines after the cut, are dropped.
    out.append(dumps_obj({"t": "end", "reason": "trimmed", "code": 0, "segments": mark.seg + 1}))
    info = {"bookmark": k, "segments": mark.seg + 1, "last_segment_polls": keep_polls,
            "original_segments": len(rec.segments), "note": mark.note}
    return out, info


# --- comparing two recordings (determinism) ---------------------------------

def sig_runs(rec: Recording) -> list[tuple[tuple[str, ...], int]]:
    """Consecutive segments with one signature, as (signature values, total polls).
    Segment boundaries inside a run (input changes, or merges in a replay's own
    record) do not change this view."""
    out: list[tuple[tuple[str, ...], int]] = []
    for s in rec.segments:
        key = tuple(s.sig.get(k, "") for k in sig_keys_in_order(s.sig))
        if out and out[-1][0] == key:
            out[-1] = (key, out[-1][1] + s.polls)
        else:
            out.append((key, s.polls))
    return out


def sig_label(key: tuple[str, ...]) -> str:
    return "scene=" + key[0] if key else "?"


@dataclass
class SegDiff:
    seg: int
    what: str          # "sig", "input", "polls", "missing"
    detail: str


def compare(a: Recording, b: Recording) -> list[SegDiff]:
    """Segment-by-segment differences between two recordings of one route.

    `sig` and `input` differences are divergences. `polls` differences inside an
    identical (sig, input) sequence are timing spread and are listed separately
    by the caller.
    """
    diffs: list[SegDiff] = []
    n = max(len(a.segments), len(b.segments))
    for i in range(n):
        if i >= len(a.segments) or i >= len(b.segments):
            diffs.append(SegDiff(i, "missing", f"segment {i} exists in only one recording "
                                               f"({len(a.segments)} vs {len(b.segments)} segments)"))
            break
        sa, sb = a.segments[i], b.segments[i]
        key = first_diff(sa.sig, sb.sig)
        if key is not None:
            diffs.append(SegDiff(i, "sig", f"{key}: {sa.sig.get(key, '')} vs {sb.sig.get(key, '')}"))
            break
        if sa.input_key() != sb.input_key():
            diffs.append(SegDiff(i, "input", f"b/x/y {sa.input_key()} vs {sb.input_key()}"))
            break
        if sa.polls != sb.polls:
            diffs.append(SegDiff(i, "polls", f"{sa.polls} vs {sb.polls}"))
    return diffs
