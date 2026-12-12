"""Start the game for a test or an agent session, in its own run folder.

A run folder holds:

    pref/            a fresh OGRE_PREF_DIR (settings, battery, mods)
    start.sav        the copy of the save the run loads (OGRE_SAVE)
    console.txt      the watched console file (OGRE_CONSOLE_FILE); absent when idle
    shots/           OGRE_SHOT_DIR
    run.log          the game's stdout and stderr
    recording.jsonl  OGRE_INPUT_RECORD (what the game received)
    run.json         pid, executable, environment, save, start time
    game.pid         the game's PID (written by the wrapper)
    exit.code        the game's exit code (written by the wrapper when it ends)

Every run sets `OGRE_NO_AUDIO=1` (AGENTS.md rule 14), `OGRE_MOD_TEST=1`,
`OGRE_BG=0` and `OGRE_MOUSE=off`, and removes every other inherited `OGRE_*` variable so a
developer's shell cannot change a test. Extra variables are passed explicitly.

The source save is hashed before the run and checked after it
(`GameRun.save_unchanged`); the run itself only ever reads the copy.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths, winjob

SPAWN = Path(__file__).resolve().parent / "_spawn.py"

PINNED_ENV = {
    "OGRE_NO_AUDIO": "1",
    "OGRE_MOD_TEST": "1",
    "OGRE_BG": "0",
    # The mouse writes cursor positions into guest RAM outside get_input, so a
    # recording made with it does not replay (cpp-deviations: Replay).
    "OGRE_MOUSE": "off",
}


class LaunchError(RuntimeError):
    pass


class Skip(RuntimeError):
    """A prerequisite (ROM, save, executable) is missing; the test is skipped."""


def speed_env(speed: float | int | None) -> str | None:
    """OGRE_SPEED for a header speed. The game parses an integer 1..64."""
    if speed is None:
        return None
    f = float(speed)
    if f != int(f) or not (1 <= int(f) <= 64):
        raise LaunchError(f"speed {speed!r} cannot be pinned: OGRE_SPEED takes an integer 1..64")
    return str(int(f))


@dataclass
class LaunchConfig:
    run_dir: Path
    exe: Path
    rom: Path
    save: Path | None = None
    speed: float | int | None = None
    record: bool = True
    replay: Path | None = None
    replay_exit: bool = False
    wait_polls: int | None = None
    console: bool = True
    exit_after_ms: int | None = None
    scene: str | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    label: str = ""


def check_prereqs(exe: Path, rom: Path, save: Path | None) -> None:
    if not rom.is_file():
        raise Skip(f"ROM not found at {rom} (set OGRE_TEST_ROM)")
    if not exe.is_file():
        raise Skip(f"executable not found at {exe} (set OGRE_TEST_EXE, or run `make null`)")
    if save is not None and not save.is_file():
        raise Skip(f"save not found at {save} (set OGRE_TEST_SAVES)")


def build_env(cfg: LaunchConfig, base: dict[str, str] | None = None) -> dict[str, str]:
    """The full environment for the game. Pure: no file is touched."""
    src = dict(os.environ if base is None else base)
    env = {k: v for k, v in src.items() if not k.upper().startswith("OGRE_")}
    run = cfg.run_dir
    env.update(PINNED_ENV)
    env["OGRE_PREF_DIR"] = str(run / "pref")
    env["OGRE_SHOT_DIR"] = str(run / "shots")
    env["OGRE_SCENE_LOG"] = "1"
    env["OGRE_TEST_COMMIT"] = src.get("OGRE_TEST_COMMIT") or paths.git_commit()
    if cfg.console:
        env["OGRE_CONSOLE_FILE"] = str(run / "console.txt")
    if cfg.record:
        env["OGRE_INPUT_RECORD"] = str(run / "recording.jsonl")
    if cfg.save is not None:
        env["OGRE_SAVE"] = str(run / "start.sav")
        env["OGRE_SAVE_RESET"] = "1"
    sp = speed_env(cfg.speed)
    if sp is not None:
        env["OGRE_SPEED"] = sp
    if cfg.replay is not None:
        env["OGRE_INPUT_REPLAY"] = str(cfg.replay)
        if cfg.replay_exit:
            env["OGRE_REPLAY_EXIT"] = "1"
        if cfg.wait_polls is not None:
            env["OGRE_REPLAY_WAIT_POLLS"] = str(cfg.wait_polls)
    if cfg.exit_after_ms:
        env["OGRE_EXIT_AFTER_MS"] = str(int(cfg.exit_after_ms))
    if cfg.scene:
        env["OGRE_SCENE"] = cfg.scene
    for k, v in cfg.extra_env.items():
        env[k] = v
    # Rule 14: no extra variable may turn audio back on.
    env["OGRE_NO_AUDIO"] = "1"
    return env


class LogTail:
    """Reads complete new lines from a growing log file."""

    def __init__(self, path: Path, offset: int = 0):
        self.path = path
        self.offset = offset
        self._partial = b""

    def read(self) -> list[str]:
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except FileNotFoundError:
            return []
        if not data:
            return []
        self.offset += len(data)
        data = self._partial + data
        parts = data.split(b"\n")
        self._partial = parts.pop()
        return [p.rstrip(b"\r").decode("utf-8", errors="replace") for p in parts]

    def flush_partial(self) -> list[str]:
        rest, self._partial = self._partial, b""
        return [rest.decode("utf-8", errors="replace")] if rest else []


class GameRun:
    """A started game, addressed through its run folder."""

    def __init__(self, run_dir: Path, wrapper: subprocess.Popen | None = None):
        self.run_dir = Path(run_dir)
        self.wrapper = wrapper
        self.info = json.loads((self.run_dir / "run.json").read_text(encoding="utf-8"))

    @property
    def log_path(self) -> Path:
        return self.run_dir / "run.log"

    @property
    def console_path(self) -> Path:
        return Path(self.info.get("console_file") or (self.run_dir / "console.txt"))

    def game_pid(self, wait_s: float = 10.0) -> int | None:
        p = self.run_dir / "game.pid"
        deadline = time.monotonic() + wait_s
        while True:
            if p.is_file():
                try:
                    return int(p.read_text().strip())
                except ValueError:
                    pass
            if time.monotonic() >= deadline or self.exit_code() is not None:
                return None
            time.sleep(0.05)

    def exit_code(self) -> int | None:
        p = self.run_dir / "exit.code"
        if not p.is_file():
            if self.wrapper is not None and self.wrapper.poll() is not None and not p.is_file():
                return -1  # the wrapper died without recording an exit code
            return None
        text = p.read_text().strip()
        try:
            return int(text)
        except ValueError:
            return -1

    def running(self) -> bool:
        return self.exit_code() is None

    def wait(self, timeout_s: float) -> int | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            code = self.exit_code()
            if code is not None:
                self._reap()
                return code
            time.sleep(0.1)
        return self.exit_code()

    def _reap(self) -> None:
        """Collect the wrapper once it has written the exit code, and drop the
        game's stored ROM copy from the settings folder."""
        if self.wrapper is not None and self.wrapper.returncode is None:
            try:
                self.wrapper.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        remove_rom_copies(self.run_dir)
        _forget(self)

    def _terminate(self, pid: int) -> None:
        try:
            if os.name == "nt":
                os.kill(pid, signal.SIGTERM)  # TerminateProcess
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    def kill(self) -> None:
        """Terminate the game first, then the wrapper. Safe to call twice, and
        from another process than the one that launched the game (`stop`)."""
        if self.exit_code() is None:
            pid = self.game_pid(wait_s=0.5)
            if pid is not None:
                self._terminate(pid)
            self.wait(10.0)
        if self.wrapper is not None:
            try:
                self.wrapper.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.wrapper.kill()
                self.wrapper.wait(timeout=10)
        else:
            wpid = int(self.info.get("wrapper_pid") or 0)
            if self.exit_code() is None and winjob.pid_alive(wpid):
                self._terminate(wpid)
        if self.exit_code() is None:
            pid = self.game_pid(wait_s=0.0)
            if pid is not None and winjob.pid_alive(pid):
                raise LaunchError(f"game process {pid} is still running after the kill")
            # The wrapper is gone and the game never reported: record it.
            (self.run_dir / "exit.code").write_text("killed\n")
        remove_rom_copies(self.run_dir)
        _forget(self)

    def save_unchanged(self) -> bool | None:
        src = self.info.get("save_source")
        before = self.info.get("save_sha256")
        if not src or not before:
            return None
        try:
            return paths.sha256_file(Path(src)) == before
        except OSError:
            return False


def prepare(cfg: LaunchConfig) -> dict:
    """Create the run folder, copy the save, write run.json. Returns its data."""
    run = cfg.run_dir
    run.mkdir(parents=True, exist_ok=True)
    (run / "pref").mkdir(exist_ok=True)
    (run / "shots").mkdir(exist_ok=True)
    for stale in ("console.txt", "game.pid", "exit.code"):
        (run / stale).unlink(missing_ok=True)
    save_sha = None
    if cfg.save is not None:
        save_sha = paths.sha256_file(cfg.save)
        shutil.copyfile(cfg.save, run / "start.sav")
    env = build_env(cfg)
    info = {
        "label": cfg.label,
        "exe": str(cfg.exe),
        "rom": str(cfg.rom),
        "cmd": [str(cfg.exe), str(cfg.rom)],
        "cwd": str(run),
        "console_file": env.get("OGRE_CONSOLE_FILE", ""),
        "log": str(run / "run.log"),
        "save_source": str(cfg.save) if cfg.save else "",
        "save_sha256": save_sha or "",
        "replay": str(cfg.replay) if cfg.replay else "",
        "env": {k: v for k, v in sorted(env.items()) if k.upper().startswith("OGRE_")},
        "start_utc": paths.utc_iso(),
    }
    return info


# --- process lifetime ------------------------------------------------------------
#
# Every game this process starts is registered until it ends, so an interrupt
# (`kill_all`) can end them. On Windows each wrapper is also put into one job
# object with kill-on-close that this process owns: when this process exits,
# however it exits, Windows ends every wrapper and game in the job. `launch`
# for an agent session (`keepalive=True`) skips that job, because the game must
# outlive the command that started it; the wrapper's own job still ends the game
# when the wrapper dies.

_LOCK = threading.Lock()
_ACTIVE: dict[str, "GameRun"] = {}
_STOPPING = threading.Event()
_JOB = None


def _parent_job():
    global _JOB
    with _LOCK:
        if _JOB is None:
            _JOB = winjob.create_kill_job() or 0
        return _JOB


def _forget(game: "GameRun") -> None:
    with _LOCK:
        _ACTIVE.pop(str(game.run_dir), None)


def kill_all() -> int:
    """End every game this process started and refuse new launches."""
    _STOPPING.set()
    with _LOCK:
        games = list(_ACTIVE.values())
    for g in games:
        try:
            g.kill()
        except (OSError, LaunchError):
            pass
    return len(games)


def launch(cfg: LaunchConfig, keepalive: bool = False) -> GameRun:
    """Start the game through the wrapper and return at once."""
    if _STOPPING.is_set():
        raise LaunchError("the run was interrupted; no new game is started")
    check_prereqs(cfg.exe, cfg.rom, cfg.save)
    info = prepare(cfg)
    run = cfg.run_dir
    env = build_env(cfg)
    log = run / "run.log"
    log.write_bytes(b"")
    cmd = [paths.interpreter(), str(SPAWN), str(log), str(run / "game.pid"), str(run / "exit.code"),
           str(run), "--", str(cfg.exe), str(cfg.rom)]
    kwargs: dict = dict(env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, cwd=str(run), close_fds=True)
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        wrapper = subprocess.Popen(cmd, **kwargs)
    except OSError as e:
        raise LaunchError(f"could not start the wrapper: {e}") from None
    game: GameRun | None = None
    try:
        if not keepalive:
            winjob.assign(_parent_job(), wrapper.pid)
        # The wrapper starts the game only after this byte, so the game is
        # created inside the job the wrapper was just put into.
        wrapper.stdin.write(b"g")
        wrapper.stdin.close()
        info["wrapper_pid"] = wrapper.pid
        info["keepalive"] = keepalive
        (run / "run.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
        game = GameRun(run, wrapper)
        with _LOCK:
            _ACTIVE[str(run)] = game
        pid = game.game_pid(wait_s=15.0)
        info["pid"] = pid
        (run / "run.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
        game.info = info
        if pid is None and game.exit_code() is None:
            raise LaunchError(f"the game did not start; see {log}")
        return game
    except BaseException:
        if game is not None:
            game.kill()
        else:
            wrapper.kill()
            wrapper.wait(timeout=10)
        raise


def run_bounded(cfg: LaunchConfig, wait_s: float) -> tuple[GameRun, int | None, bool]:
    """Launch, wait up to `wait_s` for the exit, and kill the game when it is
    still running then (or when anything goes wrong). Returns (game, exit code,
    killed)."""
    game = launch(cfg)
    killed = False
    try:
        code = game.wait(wait_s)
        if code is None:
            killed = True
            game.kill()
            code = game.exit_code()
        return game, code, killed
    finally:
        if game.exit_code() is None:
            game.kill()


def pool_map(fn, items, jobs: int) -> list:
    """`map` over a thread pool. An interrupt or an error ends every running
    game and cancels the runs that have not started."""
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(max_workers=max(1, jobs))
    try:
        return list(pool.map(fn, items))
    except BaseException:
        kill_all()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        pool.shutdown(wait=True)


ROM_SUFFIXES = (".z64", ".n64", ".v64")


def remove_rom_copies(run_dir: Path) -> int:
    """Delete the ROM the game copies into its settings folder on first boot.

    Every run has a fresh settings folder, so every run would keep a 40 MB copy
    of the ROM (copyrighted, and enough to fill a disk over a sweep). Only the
    top level of `pref/` is touched. Returns the number of files removed.
    """
    pref = Path(run_dir) / "pref"
    n = 0
    if pref.is_dir():
        for p in pref.iterdir():
            if p.is_file() and p.suffix.lower() in ROM_SUFFIXES:
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
    return n


def collect_error_log(run_dir: Path) -> str | None:
    """Copy `pref/error.log` (the crash report) into the run folder and return
    its `reason:` line, or None when the run left no crash report."""
    src = Path(run_dir) / "pref" / "error.log"
    if not src.is_file():
        return None
    dst = Path(run_dir) / "error.log"
    shutil.copyfile(src, dst)
    for ln in dst.read_text(encoding="utf-8", errors="replace").splitlines()[:20]:
        if ln.startswith("reason:"):
            return ln
    return "error.log written"


def parse_env_pairs(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in pairs:
        if "=" not in p:
            raise LaunchError(f"extra environment entry {p!r} is not NAME=VALUE")
        k, v = p.split("=", 1)
        if k.strip().upper() == "OGRE_NO_AUDIO" and v.strip() != "1":
            raise LaunchError("OGRE_NO_AUDIO is always 1 for a test run (AGENTS.md rule 14)")
        out[k.strip()] = v
    return out
