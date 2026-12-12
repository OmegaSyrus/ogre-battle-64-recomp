"""The `ctl` client: commands to a running game over the watched console file.

Transport (the game side is `console::tick` in app/src/sdl_platform.cpp):

1. Wait until the console file is gone, which means the previous command was
   consumed.
2. Take the size of `run.log` as the reply offset.
3. Write `<command>\\necho <id>\\n` to a temporary file beside the console file
   and rename it onto the console file, so the game never reads a half-written
   command.
4. Read `run.log` from the offset until `[console] echo <id>` appears. The
   lines in between are the reply.

A game without the `echo` command (builds before the test framework) prints
`[console] > echo <id>` and then `unknown command "echo"`. The input echo is
printed by the same `console_exec` call, after every earlier command has run,
so the client accepts it as the marker too.

Timeout and one retry: a command the game never read (the file is still there)
is sent again. A command the game dropped before RDRAM was mapped
(`RDRAM not mapped yet; ignoring "<command>"`) is sent again after a pause,
even though the `echo` marker after it answered: echo, quit, bookmark, shot and
track run before RDRAM is mapped. A command whose marker did not arrive is sent
again when it is read-only, or when the game never printed `[console] > <command>`.

All numbers the console takes are hexadecimal (`parse_num`); `press` polls are
given to this module in decimal and converted.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .launcher import LogTail

BUTTONS = ("a", "b", "z", "start", "l", "r", "up", "down", "left", "right",
           "cu", "cd", "cl", "cr", "none")
FORBIDDEN = {"w", "load"}           # they write guest state and taint a recording
READ_ONLY = {"c", "r", "rw", "rh", "rb", "rk", "d", "f", "fb", "s", "k", "help",
             "cover", "cv", "dmatrace", "dm", "echo"}

RE_STATE = re.compile(r"^\[console\] scene=0x[0-9A-Fa-f]+")
RE_KV = re.compile(r"(\w+)=(0x[0-9A-Fa-f]+|\d+)")
RE_WORD = re.compile(r"^\[console\] ([0-9A-Fa-f]{8}) = ([0-9A-Fa-f]+)( \(raw\))?$")
RE_BYTES = re.compile(r"^\[console\] bytes 0x([0-9A-Fa-f]{8}): ([0-9A-Fa-f ]*)$")
RE_SHOT = re.compile(r"^\[console\] shot (.+)$")


class ConsoleError(RuntimeError):
    pass


@dataclass
class Reply:
    command: str
    lines: list[str] = field(default_factory=list)
    marker: str = ""            # "echo" or "input-echo"
    attempts: int = 1

    @property
    def console(self) -> list[str]:
        """The reply's `[console]` lines without the transport's own lines."""
        out = []
        for ln in self.lines:
            if not ln.startswith("[console]"):
                continue
            if ln.startswith("[console] > echo ") or ln.startswith('[console] unknown command "echo"'):
                continue
            out.append(ln)
        return out


def ignored_line(line: str) -> str:
    """What the game prints for a console line it dropped before RDRAM is mapped."""
    return f'[console] RDRAM not mapped yet; ignoring "{line}"'


def new_id() -> str:
    return secrets.token_hex(4)


def validate(command: str) -> str:
    cmd = command.strip()
    if not cmd:
        raise ConsoleError("empty command")
    if "\n" in cmd or "\r" in cmd:
        raise ConsoleError("a command is one line")
    head = cmd.split()[0].lower()
    if head in FORBIDDEN:
        raise ConsoleError(f"`{head}` writes guest state and taints a recording; ctl does not send it")
    return cmd


def press_command(buttons: str, polls: int, x: float | None = None, y: float | None = None) -> str:
    """`press <buttons> <polls-in-hex> [x y]`. `polls` is decimal here."""
    names = [b.strip().lower() for b in buttons.split("+")]
    bad = [b for b in names if b not in BUTTONS]
    if bad or not names:
        raise ConsoleError(f"unknown button(s) {', '.join(bad) or buttons!r}; use + to join: "
                           + ", ".join(BUTTONS))
    if polls < 1:
        raise ConsoleError("polls must be at least 1")
    cmd = f"press {'+'.join(names)} {polls:X}"
    if x is not None or y is not None:
        cmd += " %g %g" % (x or 0.0, y or 0.0)
    return cmd


def read_command(addr: str, count: int = 1, width: str = "word") -> str:
    op = {"word": "r", "half": "rh", "byte": "rb"}[width]
    a = addr.lower().removeprefix("0x")
    int(a, 16)  # raises ValueError on junk
    if count < 1:
        raise ConsoleError("count must be at least 1")
    return f"{op} {a} {count:X}"


def parse_state(lines: list[str]) -> dict[str, int] | None:
    """The `c` reply as integers. `step` is printed in decimal, the rest in hex."""
    for ln in lines:
        if RE_STATE.match(ln):
            out: dict[str, int] = {}
            for k, v in RE_KV.findall(ln):
                out[k] = int(v, 16) if v.lower().startswith("0x") else int(v)
            return out
    return None


def parse_reads(lines: list[str]) -> list[tuple[int, int]]:
    """`r`/`rh` lines as (address, value); `rb` as one (address, byte) per byte."""
    out: list[tuple[int, int]] = []
    for ln in lines:
        m = RE_WORD.match(ln)
        if m:
            out.append((int(m.group(1), 16), int(m.group(2), 16)))
            continue
        m = RE_BYTES.match(ln)
        if m:
            base = int(m.group(1), 16)
            for k, b in enumerate(m.group(2).split()):
                out.append((base + k, int(b, 16)))
    return out


class ConsoleClient:
    """Sends commands to one game through its console file and run.log."""

    def __init__(self, console_path: Path, log_path: Path,
                 exit_code: Callable[[], int | None] | None = None, poll_s: float = 0.05):
        self.console_path = Path(console_path)
        self.log_path = Path(log_path)
        self.exit_code = exit_code or (lambda: None)
        self.poll_s = poll_s

    def _log_size(self) -> int:
        try:
            return self.log_path.stat().st_size
        except FileNotFoundError:
            return 0

    def _wait_gone(self, deadline: float) -> bool:
        while self.console_path.exists():
            if time.monotonic() >= deadline:
                return False
            self._check_alive()
            time.sleep(self.poll_s)
        return True

    def _check_alive(self) -> None:
        code = self.exit_code()
        if code is not None:
            raise ConsoleError(f"the game is not running (exit code {code})")

    def _write(self, text: str, tag: str) -> None:
        tmp = self.console_path.with_name(self.console_path.name + f".{tag}.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.console_path)

    def write_only(self, command: str, timeout_s: float = 10.0) -> None:
        """Send a command with no marker (used for `quit`, which ends the game)."""
        cmd = validate(command)
        if not self._wait_gone(time.monotonic() + timeout_s):
            raise ConsoleError(f"{self.console_path} was not consumed within {timeout_s:.0f} s")
        self._write(cmd + "\n", new_id())

    def quit(self, code: int, wait_s: float = 30.0, timeout_s: float = 10.0) -> int | None:
        """Send `quit <code>` and wait for the process to end. Returns its exit
        code, or None when it is still running after `wait_s`."""
        if not 0 <= code <= 255:
            raise ConsoleError("quit takes an exit code 0..255")
        tail = LogTail(self.log_path, self._log_size())
        self.write_only(f"quit {code}", timeout_s=timeout_s)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            for ln in tail.read():
                if ln.startswith('[console] unknown command "quit"'):
                    raise ConsoleError("this executable has no `quit` command; end the run with `stop`")
            got = self.exit_code()
            if got is not None:
                return got
            time.sleep(self.poll_s)
        return None

    def send(self, command: str, timeout_s: float = 10.0, retries: int = 1) -> Reply:
        cmd = validate(command)
        head = cmd.split()[0].lower()
        idempotent = head in READ_ONLY
        attempts = 0
        resend = True
        tail: LogTail | None = None
        ident = ""
        collected: list[str] = []
        budget = retries
        overall = time.monotonic() + timeout_s * (retries + 1) + 30.0
        while True:
            attempts += 1
            deadline = time.monotonic() + timeout_s
            if resend:
                if not self._wait_gone(deadline):
                    raise ConsoleError(f"{self.console_path} is still present after {timeout_s:.0f} s: "
                                       "the game is not reading its console file "
                                       "(is OGRE_CONSOLE_FILE set, and has the game finished booting?)")
                self._check_alive()
                ident = new_id()
                tail = LogTail(self.log_path, self._log_size())
                collected = []
                self._write(f"{cmd}\necho {ident}\n", ident)
                resend = False
            assert tail is not None
            result = self._await(tail, ident, cmd, collected, deadline)
            if result in ("echo", "input-echo") and any(ln == ignored_line(cmd) for ln in collected):
                # The marker came back, but the command itself was dropped:
                # `echo` (like quit, bookmark, shot and track) runs before RDRAM
                # is mapped, and every other command is ignored until then.
                result = "not-mapped"
            if result in ("echo", "input-echo"):
                return Reply(cmd, collected, result, attempts)
            if result == "not-mapped":
                # Nothing ran. Resend after a pause, within the overall bound.
                if time.monotonic() >= overall:
                    raise ConsoleError("the game kept answering `RDRAM not mapped yet`")
                time.sleep(0.5)
                resend = True
                continue
            # Timeout.
            if budget <= 0:
                if self.console_path.exists():
                    raise ConsoleError(f"the game did not read {self.console_path} within {timeout_s:.0f} s "
                                       "(is OGRE_CONSOLE_FILE set, and has the game finished booting?)")
                raise ConsoleError(f"no reply to `{cmd}` within {timeout_s:.0f} s "
                                   f"(marker `[console] echo {ident}`, {attempts} attempt(s)); "
                                   f"{len(collected)} log line(s) arrived")
            budget -= 1
            if self.console_path.exists():
                # Never read: take it back and send again.
                try:
                    self.console_path.unlink()
                    resend = True
                except OSError:
                    resend = False  # the game has it open right now; keep waiting
            else:
                # A read-only command is always safe to send again. Any other
                # command is sent again only when the game never echoed it.
                ran = any(ln == f"[console] > {cmd}" for ln in collected)
                resend = idempotent or not ran

    def _await(self, tail: LogTail, ident: str, cmd: str, collected: list[str], deadline: float) -> str:
        want = f"[console] echo {ident}"
        want_input = f"[console] > echo {ident}"
        not_mapped = ignored_line(f"echo {ident}")
        saw_input: float | None = None
        while True:
            for ln in tail.read():
                if ln == want:
                    return "echo"
                if ln == not_mapped:
                    return "not-mapped"
                if ln == want_input:
                    saw_input = time.monotonic()
                    continue
                if saw_input is not None and ln.startswith('[console] unknown command "echo"'):
                    return "input-echo"
                collected.append(ln)
            if saw_input is not None and time.monotonic() - saw_input > 0.5:
                return "input-echo"
            if time.monotonic() >= deadline:
                return "timeout"
            code = self.exit_code()
            if code is not None:
                # Read what is left, then report.
                for ln in tail.read() + tail.flush_partial():
                    if ln == want:
                        return "echo"
                    collected.append(ln)
                raise ConsoleError(f"the game exited (exit code {code}) before answering `{cmd}`")
            time.sleep(self.poll_s)
