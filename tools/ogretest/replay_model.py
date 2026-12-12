"""A pure-Python model of the replay rule (the spec's `OGRE_INPUT_REPLAY`).

The C++ player in `app/src/input_record.cpp` must behave exactly like this
model. The unit tests drive the model with fake poll sources, so the rule is
tested without the game.

The rule, per input poll, with `live` the signature read at the top of the poll:

0. Before segment 0, hold an idle pad until `live == seg[0].sig`; idle poll
   number `wait_bound + 1` is a timeout (`held` = idle polls, `polls=0`). An
   empty recording ends with `ok` on the first poll. The poll on which `live` first equals
   a segment's signature belongs to that segment.
1. Advance as far as the rules allow:
   - last segment: done when `held >= polls`; otherwise no lookahead;
   - counted (`seg[i+1].sig == seg[i].sig`): advance when `held >= polls`;
   - waiting (`seg[i+1].sig != seg[i].sig`): advance when `live == seg[i+1].sig`
     (early arrival is accepted); otherwise skip to the first `j` in
     `i+2 .. i+8` with `live == seg[j].sig` when every segment between is
     passive (same `b`, `x`, `y` as `seg[i]`).
2. Counted mode (and the last segment): `live != seg[i].sig` is a MISMATCH
   `kind=sig`. Waiting mode: any live value is allowed until
   `held > polls + wait_bound`, which is a MISMATCH `kind=timeout`.
3. Apply `seg[i]`'s input, `held += 1`.
4. A mark recorded at `(i, held before the increment)` is reported, and its
   probes are compared; a difference is a MISMATCH `kind=probe`.

Marks (cpp-deviations, round 2): each mark is checked exactly once, at the
first of (a) step 4 of the poll that applies its segment with
`held_before == polls_in_seg`, or (b) the moment the player leaves its segment
in step 1 (a counted advance, a waiting advance, a skip-ahead past it: every
mark of segments `i .. j-1`, or the `ok` after the last segment). A leave-time
check prints `[replay] mark n=<n> seg=<i>` with `i` the segment being left,
uses `held` = the polls applied in that segment, and a probe difference there
is a MISMATCH with that `seg`/`held` and `polls` of segment `i`; that poll
applies no input.

The model prints the same `[replay]` lines the player prints, so a test can
compare them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator

from .recording import Mark, Recording, Segment, first_diff, norm_sig, sig_equal

DEFAULT_WAIT_BOUND = 1800
SKIP_AHEAD = 8
IDLE = ("0000", 0.0, 0.0)

RUNNING, OK, MISMATCH = "running", "ok", "mismatch"


@dataclass
class Mismatch:
    seg: int
    kind: str              # "sig" | "timeout" | "probe"
    key: str
    expected: str
    live: str
    held: int
    polls: int

    def line(self) -> str:
        return (f"[replay] MISMATCH seg={self.seg} kind={self.kind} key={self.key} "
                f"expected={self.expected} live={self.live} held={self.held} polls={self.polls}")


@dataclass
class PollResult:
    b: str
    x: float
    y: float
    seg: int               # segment whose input was applied (-1: idle before seg 0 or after the end)
    lines: list[str] = field(default_factory=list)


class ReplayModel:
    """State machine for one replay. Call `poll(live)` once per input poll."""

    def __init__(self, rec: Recording, wait_bound: int = DEFAULT_WAIT_BOUND,
                 probe_reader: Callable[[Mark], dict[str, str]] | None = None,
                 path: str = "<recording>"):
        self.rec = rec
        self.segs: list[Segment] = rec.segments
        self.wait_bound = wait_bound
        self.probe_reader = probe_reader
        self.i = -1                 # -1: waiting for segment 0
        self.held = 0
        self.pre_polls = 0
        self.total_polls = 0        # polls that applied a segment's input
        self.status = RUNNING
        self.mismatch: Mismatch | None = None
        self.marks: list[Mark] = list(rec.marks)     # recording order, as the player keeps them
        self.checked: set[int] = set()                # indexes into self.marks
        self.lines: list[str] = [f"[replay] start segments={len(self.segs)} file={path}"]

    # -- helpers ---------------------------------------------------------
    @property
    def last(self) -> int:
        return len(self.segs) - 1

    def _passive(self, j: int, i: int) -> bool:
        return self.segs[j].input_key() == self.segs[i].input_key()

    def _advance_to(self, j: int, out: list[str]) -> None:
        self.i = j
        self.held = 0
        out.append(f"[replay] progress seg={j}/{len(self.segs)}")

    def _fail(self, mm: Mismatch, out: list[str]) -> PollResult:
        self.status = MISMATCH
        self.mismatch = mm
        out.append(mm.line())
        self.lines.extend(out)
        return PollResult(*IDLE, seg=-1, lines=out)

    def _check_mark(self, k: int, out: list[str]) -> Mismatch | None:
        """Report mark `k` and compare its probes (recorded order; a name the
        reader does not know is skipped). Returns the probe mismatch, if any."""
        m = self.marks[k]
        self.checked.add(k)
        out.append(f"[replay] mark n={m.n} seg={self.i}")
        if m.probe and self.probe_reader is not None:
            got = {name: str(v).upper() for name, v in self.probe_reader(m).items()}
            for name, want in m.probe.items():
                if name in got and got[name] != want:
                    return Mismatch(self.i, "probe", name, want, got[name], self.held,
                                    self.segs[self.i].polls)
        return None

    def _leave(self, start: int, stop: int, out: list[str]) -> Mismatch | None:
        """The player leaves segments [start, stop): check their unchecked marks."""
        for k, m in enumerate(self.marks):
            if k not in self.checked and start <= m.seg < stop:
                mm = self._check_mark(k, out)
                if mm is not None:
                    return mm
        return None

    def _finish(self, out: list[str]) -> PollResult:
        self.status = OK
        out.append(f"[replay] ok segments={len(self.segs)} polls={self.total_polls}")
        self.lines.extend(out)
        return PollResult(*IDLE, seg=-1, lines=out)

    # -- the rule --------------------------------------------------------
    def poll(self, live: dict[str, str]) -> PollResult:
        out: list[str] = []
        live = norm_sig(live)
        if self.status != RUNNING:
            return PollResult(*IDLE, seg=-1, lines=out)

        # 0. Before segment 0. An empty recording is done at once.
        if self.i < 0:
            if not self.segs:
                return self._finish(out)
            first = self.segs[0]
            if sig_equal(live, first.sig):
                self._advance_to(0, out)
            else:
                self.pre_polls += 1
                if self.pre_polls > self.wait_bound:
                    key = first_diff(first.sig, live) or "scene"
                    return self._fail(Mismatch(0, "timeout", key, first.sig.get(key, ""),
                                               live.get(key, ""), self.pre_polls, 0), out)
                self.lines.extend(out)
                return PollResult(*IDLE, seg=-1, lines=out)

        # 1. Advance as far as the rules allow.
        while True:
            cur = self.segs[self.i]
            if self.i == self.last:
                if self.held >= cur.polls:
                    mm = self._leave(self.i, len(self.segs), out)
                    if mm is not None:
                        return self._fail(mm, out)
                    return self._finish(out)
                break
            nxt = self.segs[self.i + 1]
            if sig_equal(nxt.sig, cur.sig):
                if self.held >= cur.polls:
                    mm = self._leave(self.i, self.i + 1, out)
                    if mm is not None:
                        return self._fail(mm, out)
                    self._advance_to(self.i + 1, out)
                    continue
                break
            if sig_equal(live, nxt.sig):
                mm = self._leave(self.i, self.i + 1, out)
                if mm is not None:
                    return self._fail(mm, out)
                self._advance_to(self.i + 1, out)
                continue
            target = None
            for j in range(self.i + 2, min(self.i + SKIP_AHEAD, self.last) + 1):
                if sig_equal(live, self.segs[j].sig) and all(
                        self._passive(k, self.i) for k in range(self.i + 1, j)):
                    target = j
                    break
            if target is not None:
                mm = self._leave(self.i, target, out)
                if mm is not None:
                    return self._fail(mm, out)
                self._advance_to(target, out)
                continue
            break

        # 2. Check the live signature.
        cur = self.segs[self.i]
        counted = self.i == self.last or sig_equal(self.segs[self.i + 1].sig, cur.sig)
        if counted:
            key = first_diff(cur.sig, live)
            if key is not None:
                return self._fail(Mismatch(self.i, "sig", key, cur.sig.get(key, ""),
                                           live.get(key, ""), self.held, cur.polls), out)
        else:
            if self.held > cur.polls + self.wait_bound:
                nsig = self.segs[self.i + 1].sig
                key = first_diff(nsig, live) or "scene"
                return self._fail(Mismatch(self.i, "timeout", key, nsig.get(key, ""),
                                           live.get(key, ""), self.held, cur.polls), out)

        # 3. Apply the segment's input.
        held_before = self.held
        self.held += 1
        self.total_polls += 1
        result = PollResult(cur.b, cur.x, cur.y, seg=self.i, lines=out)

        # 4. Unchecked marks at (i, held before the increment). The poll keeps
        # the segment's input even when a probe differs, and the mismatch
        # reports the position the mark names.
        for k, m in enumerate(self.marks):
            if k in self.checked or m.seg != self.i or m.polls_in_seg != held_before:
                continue
            self.held = held_before
            mm = self._check_mark(k, out)
            if mm is not None:
                self._fail(mm, out)
                return result
            self.held = held_before + 1
        self.lines.extend(out)
        return result


# --- fake poll sources --------------------------------------------------------

def timeline(rec: Recording, boot: Iterable[tuple[dict[str, str], int]] = (),
             tail: dict[str, str] | None = None, tail_polls: int = 0) -> Iterator[dict[str, str]]:
    """The live signature a faithful game shows, poll by poll: the boot
    signatures first (each `(sig, polls)`), then every segment's signature for
    its recorded poll count, then `tail` for `tail_polls` polls."""
    for sig, n in boot:
        for _ in range(n):
            yield dict(sig)
    for s in rec.segments:
        for _ in range(s.polls):
            yield dict(s.sig)
    if tail is not None:
        for _ in range(tail_polls):
            yield dict(tail)


def expand(spec: Iterable[tuple[dict[str, str], int]]) -> Iterator[dict[str, str]]:
    """A live signature sequence from `(sig, polls)` runs."""
    for sig, n in spec:
        for _ in range(n):
            yield dict(sig)


@dataclass
class RunResult:
    status: str
    mismatch: Mismatch | None
    applied: list[tuple[str, float, float, int]]   # (b, x, y, seg) per poll
    lines: list[str]
    polls: int

    def inputs_by_segment(self) -> list[tuple[int, str, float, float, int]]:
        """Run-length view of the applied inputs: (seg, b, x, y, count)."""
        out: list[tuple[int, str, float, float, int]] = []
        for b, x, y, seg in self.applied:
            if seg < 0:
                continue
            if out and out[-1][0] == seg:
                s, bb, xx, yy, n = out[-1]
                out[-1] = (s, bb, xx, yy, n + 1)
            else:
                out.append((seg, b, x, y, 1))
        return out


def run(model: ReplayModel, source: Iterable[dict[str, str]], max_polls: int = 10_000_000) -> RunResult:
    """Feed a poll source to the model until it ends or the source runs dry."""
    applied: list[tuple[str, float, float, int]] = []
    n = 0
    for live in source:
        if model.status != RUNNING or n >= max_polls:
            break
        r = model.poll(live)
        applied.append((r.b, r.x, r.y, r.seg))
        n += 1
    return RunResult(model.status, model.mismatch, applied, list(model.lines), n)


class ReactiveGame:
    """A fake game whose signature follows the input it receives.

    `script` is a list of states `(sig, need_input, polls_after)`: the game sits
    in `sig` until it has received `need_input` (a `(b, x, y)` tuple, or None for
    no requirement) for `polls_after` polls in a row, then moves to the next
    state. This lets a test check that the replay drives the game, rather than
    only reading a fixed timeline.
    """

    def __init__(self, script: list[tuple[dict[str, str], tuple[str, float, float] | None, int]]):
        self.script = script
        self.k = 0
        self.count = 0

    def signature(self) -> dict[str, str]:
        return dict(self.script[min(self.k, len(self.script) - 1)][0])

    def feed(self, b: str, x: float, y: float) -> None:
        if self.k >= len(self.script) - 1:
            return
        _, need, after = self.script[self.k]
        if need is None or (b.upper(), float(x), float(y)) == (need[0].upper(), float(need[1]), float(need[2])):
            self.count += 1
        else:
            self.count = 0
        if self.count >= after:
            self.k += 1
            self.count = 0


def run_reactive(model: ReplayModel, game: ReactiveGame, max_polls: int = 100_000) -> RunResult:
    applied: list[tuple[str, float, float, int]] = []
    n = 0
    while model.status == RUNNING and n < max_polls:
        r = model.poll(game.signature())
        applied.append((r.b, r.x, r.y, r.seg))
        game.feed(r.b, r.x, r.y)
        n += 1
    return RunResult(model.status, model.mismatch, applied, list(model.lines), n)
