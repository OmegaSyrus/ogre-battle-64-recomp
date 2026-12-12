"""Process wrapper that starts the game with its output in a log file.

Usage (internal): python _spawn.py <log> <pid-file> <exit-file> <cwd> -- <exe> [args...]

On Windows the game is a GUI-subsystem executable. Builds before the test
framework call `AttachConsole(ATTACH_PARENT_PROCESS)` at startup and, when that
succeeds, reopen stdout/stderr on the parent's console, so a redirected log
stays empty. The launcher starts this wrapper with `DETACHED_PROCESS`; the
wrapper has no console, the game's `AttachConsole` fails, and the game keeps the
log file it was given.

Handshake: the wrapper reads one byte from stdin before it starts the game. The
launcher sends `g` after it has put the wrapper into its job object, so the game
is created inside that job. EOF without `g` (the launcher died) starts nothing.

On Windows the wrapper also puts the game into a job of its own with
kill-on-close, so a killed wrapper takes the game with it.

The wrapper writes the game's PID to <pid-file> once it is running and the
game's exit code (decimal, as the OS reports it) to <exit-file> when it ends.
The exit code goes through a file because a Windows status such as 0xC0000005
does not survive `sys.exit`.
"""

from __future__ import annotations

import os
import subprocess
import sys

import winjob  # same directory; this file runs as a script


def main(argv: list[str]) -> int:
    if "--" not in argv or argv.index("--") != 4:
        sys.stderr.write(__doc__)
        return 2
    log_path, pid_path, exit_path, cwd = argv[:4]
    cmd = argv[5:]
    go = sys.stdin.buffer.read(1) if sys.stdin is not None else b"g"
    if go != b"g":
        return 3
    with open(log_path, "ab", buffering=0) as log:
        try:
            proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, cwd=cwd)
        except OSError as e:
            log.write(("[ogretest] could not start %s: %s\n" % (cmd[0] if cmd else "?", e)).encode())
            with open(exit_path, "w") as f:
                f.write("spawn-failed\n")
            return 1
        job = winjob.create_kill_job()
        winjob.assign(job, proc.pid)
        tmp = pid_path + ".tmp"
        with open(tmp, "w") as f:
            f.write("%d\n" % proc.pid)
        os.replace(tmp, pid_path)
        code = proc.wait()
    tmp = exit_path + ".tmp"
    with open(tmp, "w") as f:
        f.write("%d\n" % code)
    os.replace(tmp, exit_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
