"""The ctl client: command building, reply parsing, and the echo-marker transport
against a fake game that consumes the console file the way `console::tick` does."""

from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path

from _common import Scratch

from ogretest import console
from ogretest.console import ConsoleClient, ConsoleError


class Commands(unittest.TestCase):
    def test_press_converts_polls_to_hex(self):
        self.assertEqual(console.press_command("start", 10), "press start A")
        self.assertEqual(console.press_command("A+Z", 255), "press a+z FF")
        self.assertEqual(console.press_command("none", 60, -1, 0), "press none 3C -1 0")

    def test_press_rejects_unknown_buttons(self):
        with self.assertRaisesRegex(ConsoleError, "zl"):
            console.press_command("a+zl", 4)
        with self.assertRaises(ConsoleError):
            console.press_command("a", 0)

    def test_read(self):
        self.assertEqual(console.read_command("0x800E810E", 2, "half"), "rh 800e810e 2")
        self.assertEqual(console.read_command("800E91D0", 28, "byte"), "rb 800e91d0 1C")
        with self.assertRaises(ValueError):
            console.read_command("zzz")

    def test_forbidden(self):
        for cmd in ("w 80000000 1", "W 80000000 1", "load", "load x.ckpt"):
            with self.assertRaises(ConsoleError):
                console.validate(cmd)
        with self.assertRaises(ConsoleError):
            console.validate("c\nw 80000000 1")
        self.assertEqual(console.validate("  c  "), "c")


class Parsing(unittest.TestCase):
    def test_state(self):
        st = console.parse_state(["[console] > c", "[console] scene=0x0005 pending=0x0009 desc=0x8018FD70 "
                                                    "mask=0x00000002 step=12 next=0x0001 spin=0xFFFF"])
        self.assertEqual(st, {"scene": 5, "pending": 9, "desc": 0x8018FD70, "mask": 2, "step": 12, "next": 1,
                              "spin": 0xFFFF})
        self.assertIsNone(console.parse_state(["[console] > c"]))

    def test_state_with_root_and_the_real_pending_word(self):
        # Newer builds print `root=` (0x800E8214, the old `pending=`) and make
        # `pending=` the real pending scene word 0x800C4C26.
        st = console.parse_state(["[console] scene=0x0004 root=0x0009 pending=0xFFFF desc=0x8018FB40 "
                                  "mask=0x00008000 step=0 next=0x0000 spin=0xFFFF"])
        self.assertEqual((st["scene"], st["root"], st["pending"], st["desc"]), (4, 9, 0xFFFF, 0x8018FB40))

    def test_reads(self):
        got = console.parse_reads(["[console] 800E810E = 0005", "[console] 80000000 = 3C1A8000",
                                   "[console] 80000004 = 0000ABCD (raw)", "[console] bytes 0x800E91D0: 01 02 FF"])
        self.assertEqual(got, [(0x800E810E, 5), (0x80000000, 0x3C1A8000), (0x80000004, 0xABCD),
                               (0x800E91D0, 1), (0x800E91D1, 2), (0x800E91D2, 0xFF)])

    def test_reply_console_lines_drop_the_transport(self):
        r = console.Reply("c", ["[renderer] x", "[console] > c", "[console] scene=0x0004",
                                "[console] > echo ab12", '[console] unknown command "echo" (try help)'])
        self.assertEqual(r.console, ["[console] > c", "[console] scene=0x0004"])


class FakeConsoleGame(threading.Thread):
    """Polls the console file like `console::tick`: read it whole, remove it,
    run each line. `mode` selects the game's behaviour."""

    def __init__(self, console_path: Path, log_path: Path, mode: str = "echo", delay: float = 0.0):
        super().__init__(daemon=True)
        self.console_path, self.log_path, self.mode, self.delay = console_path, log_path, mode, delay
        self.stop = threading.Event()
        self.executed: list[str] = []
        # "boot": the current game, where echo/quit/bookmark/shot/track answer
        # before RDRAM is mapped and every other command is dropped.
        # "boot-old": a build that drops every line, echo included.
        self.not_mapped = 2 if mode in ("boot", "boot-old") else 0

    def out(self, text: str) -> None:
        with open(self.log_path, "ab") as f:
            f.write(text.encode())

    def run(self) -> None:
        time.sleep(self.delay)
        while not self.stop.is_set():
            if self.mode != "dead" and self.console_path.exists():
                text = self.console_path.read_text()
                self.console_path.unlink()
                buf = ""
                for line in text.split("\n"):
                    line = line.strip()
                    if not line:
                        continue
                    early = self.mode == "boot" and line.split()[0] in ("echo", "quit", "bookmark", "shot", "track")
                    if self.not_mapped and not early:
                        buf += f'[console] RDRAM not mapped yet; ignoring "{line}"\n'
                        continue
                    self.executed.append(line)
                    buf += "[renderer] noise\n"
                    buf += f"[console] > {line}\n"
                    head = line.split()[0]
                    if head == "echo":
                        if self.mode in ("echo", "boot", "boot-old"):
                            buf += f"[console] echo {line.split()[1]}\n"
                        elif self.mode == "old":
                            buf += '[console] unknown command "echo" (try help)\n'
                        elif self.mode == "lost-echo":
                            pass
                    elif head == "c":
                        buf += "[console] scene=0x0004 pending=0x0009 desc=0x8018FB40 mask=0x00008000 step=0 " \
                               "next=0x0000 spin=0xFFFF\n"
                if self.not_mapped:
                    self.not_mapped -= 1
                if self.mode == "split":
                    half = len(buf) // 2
                    self.out(buf[:half])
                    time.sleep(0.1)
                    self.out(buf[half:])
                else:
                    self.out(buf)
            time.sleep(0.01)


class Transport(unittest.TestCase):
    def client(self, d: Path, mode: str, delay: float = 0.0):
        log = d / "run.log"
        log.write_bytes(b"[boot] start\n")
        game = FakeConsoleGame(d / "console.txt", log, mode, delay)
        game.start()
        self.addCleanup(game.stop.set)
        return ConsoleClient(d / "console.txt", log, poll_s=0.01), game

    def test_echo_marker(self):
        with Scratch() as d:
            c, game = self.client(d, "echo")
            r = c.send("c", timeout_s=3)
            self.assertEqual(r.marker, "echo")
            self.assertEqual(r.console[1], "[console] scene=0x0004 pending=0x0009 desc=0x8018FB40 mask=0x00008000 "
                                           "step=0 next=0x0000 spin=0xFFFF")
            self.assertIn("[renderer] noise", r.lines)
            self.assertFalse((d / "console.txt").exists())
            self.assertEqual(list(d.glob("*.tmp")), [])

    def test_old_game_without_echo(self):
        with Scratch() as d:
            c, _ = self.client(d, "old")
            r = c.send("c", timeout_s=3)
            self.assertEqual(r.marker, "input-echo")
            self.assertEqual(console.parse_state(r.console)["scene"], 4)

    def test_reply_split_across_writes(self):
        with Scratch() as d:
            c, _ = self.client(d, "split")
            r = c.send("c", timeout_s=3)
            self.assertEqual(console.parse_state(r.console)["scene"], 4)

    def test_sequential_commands_get_their_own_replies(self):
        with Scratch() as d:
            c, game = self.client(d, "echo")
            for _ in range(3):
                r = c.send("c", timeout_s=3)
                self.assertEqual(sum(ln.startswith("[console] scene=") for ln in r.lines), 1)
            self.assertEqual([e.split()[0] for e in game.executed], ["c", "echo"] * 3)

    def test_command_dropped_before_rdram_is_resent(self):
        # The echo marker answers while the command itself was ignored: the
        # client must not report the press as delivered.
        with Scratch() as d:
            c, game = self.client(d, "boot")
            r = c.send("press a 4", timeout_s=3)
            self.assertEqual(r.marker, "echo")
            self.assertEqual(r.attempts, 3)
            self.assertEqual(game.executed.count("press a 4"), 1)
            self.assertIn("[console] > press a 4", r.console)

    def test_dropped_echo_on_an_older_build_is_resent(self):
        with Scratch() as d:
            c, game = self.client(d, "boot-old")
            r = c.send("c", timeout_s=3)
            self.assertEqual(r.attempts, 3)
            self.assertEqual(game.executed.count("c"), 1)

    def test_unread_file_is_taken_back_and_resent_once(self):
        with Scratch() as d:
            c, game = self.client(d, "echo", delay=0.8)     # the game starts reading late
            r = c.send("c", timeout_s=0.5, retries=1)
            self.assertEqual(r.attempts, 2)
            self.assertEqual(game.executed.count("c"), 1)

    def test_lost_marker_times_out_after_one_retry(self):
        with Scratch() as d:
            c, game = self.client(d, "lost-echo")
            t0 = time.monotonic()
            with self.assertRaisesRegex(ConsoleError, "no reply"):
                c.send("press a 4", timeout_s=0.4, retries=1)
            self.assertLess(time.monotonic() - t0, 3)
            self.assertEqual(game.executed.count("press a 4"), 1)    # never resent: it is not read-only

    def test_read_only_command_is_resent_when_its_marker_is_lost(self):
        with Scratch() as d:
            c, game = self.client(d, "lost-echo")
            with self.assertRaisesRegex(ConsoleError, "no reply"):
                c.send("c", timeout_s=0.4, retries=1)
            self.assertEqual(game.executed.count("c"), 2)

    def test_dead_game(self):
        with Scratch() as d:
            c, _ = self.client(d, "dead")
            with self.assertRaisesRegex(ConsoleError, "did not read"):
                c.send("c", timeout_s=0.3, retries=0)
            with self.assertRaisesRegex(ConsoleError, "still present"):
                c.send("c", timeout_s=0.3, retries=0)

    def test_exited_game(self):
        with Scratch() as d:
            log = d / "run.log"
            log.write_bytes(b"")
            c = ConsoleClient(d / "console.txt", log, exit_code=lambda: 3, poll_s=0.01)
            with self.assertRaisesRegex(ConsoleError, "exit code 3"):
                c.send("c", timeout_s=1)


if __name__ == "__main__":
    unittest.main()
