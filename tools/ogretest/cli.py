"""Command-line interface of `tools/ogretest.py`.

Subcommands:

  launch       start the game in a fresh run folder and return (agent sessions)
  ctl          send one console command to a launched game and print the reply
  stop         end a launched game and check its save
  replay       replay one recording or test and report the result
  determinism  replay one recording N times and compare the runs
  run          run a test set (smoke, nightly, all) and write junit.xml + summary.txt
  promote      turn a tracked session into a test
  sweep        boot every scene id with OGRE_SCENE and compare with the baseline
  cover-trend  measure execution coverage for this build and append it to the trend file

Every game run sets OGRE_NO_AUDIO=1 (AGENTS.md rule 14). Exit codes: 0 success
(or a skip for a missing ROM, save or executable, reported as SKIP), 1 a test
failed, 2 a usage or setup error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import (console as console_mod, cover, launcher, manifest as manifest_mod, paths, promote as promote_mod,
               report, runner, shots, sweep as sweep_mod)
from .console import ConsoleClient, ConsoleError
from .launcher import GameRun, LaunchConfig, LaunchError, Skip


# --- helpers -------------------------------------------------------------------

def _latest_run() -> Path | None:
    root = paths.runs_root()
    if not root.is_dir():
        return None
    cands = [p.parent for p in root.glob("*/run.json")]
    if not cands:
        return None
    return max(cands, key=lambda p: (p / "run.json").stat().st_mtime)


def _run_dir(arg: str | None) -> Path:
    if arg:
        p = Path(arg)
        return p if p.is_absolute() else (Path.cwd() / p).resolve()
    env = os.environ.get("OGRE_TEST_RUN")
    if env:
        return Path(env)
    latest = _latest_run()
    if latest is None:
        raise SystemExit("ogretest: no run folder; pass --run <dir> (printed by `launch`)")
    return latest


def _game(run_dir: Path) -> GameRun:
    if not (run_dir / "run.json").is_file():
        raise SystemExit(f"ogretest: {run_dir} has no run.json (not a launched run folder)")
    return GameRun(run_dir)


def _scene_id(text: str) -> int:
    names = {v: k for k, v in sweep_mod.scene_names().items()}
    if text in names:
        return names[text]
    return int(text, 16)


def _finish(results: list[report.TestResult], suite: str, run_root: Path, extra: list[str] | None = None) -> int:
    junit, summary = report.write(run_root, results, suite, extra)
    print()
    print(summary.read_text(encoding="utf-8"), end="")
    print(f"reports: {paths.rel(junit)}, {paths.rel(summary)}")
    if results and all(r.status == "skip" for r in results):
        print("SKIP: " + results[0].message)
        return 0
    return 1 if any(r.failed for r in results) else 0


# --- launch / ctl / stop --------------------------------------------------------

def cmd_launch(a: argparse.Namespace) -> int:
    extra = launcher.parse_env_pairs(a.env)
    run_dir = Path(a.run_dir).resolve() if a.run_dir else paths.new_run_root("launch")
    save = paths.resolve_save(a.save) if a.save else None
    if save is None:
        print("note: no --save; an agent drives the game only from a prepared save (AGENTS.md rules 9 and 11)",
              file=sys.stderr)
    replay = Path(a.replay).resolve() if a.replay else None
    speed = a.speed
    if replay is not None and speed is None:
        speed = runner.recording.load(replay).speed
    cfg = LaunchConfig(run_dir=run_dir, exe=Path(a.exe) if a.exe else paths.exe_path(a.gpu), rom=paths.rom_path(),
                       save=save, speed=speed, record=not a.no_record, replay=replay, replay_exit=a.replay_exit,
                       exit_after_ms=a.exit_after_ms, scene=a.scene, extra_env=extra, label="launch")
    try:
        game = launcher.launch(cfg, keepalive=True)
    except Skip as e:
        print(f"SKIP: {e}")
        return 0
    except LaunchError as e:
        print(f"ogretest launch: {e}", file=sys.stderr)
        return 2
    print(run_dir)
    print(f"pid {game.info.get('pid')}; log {paths.rel(game.log_path)}; "
          f"stop with: {paths.tool_cmd('stop', '--run', str(run_dir))}", file=sys.stderr)
    return 0


def _print_reply(reply: console_mod.Reply, show_all: bool) -> None:
    for ln in (reply.lines if show_all else reply.console):
        print(ln)


def cmd_ctl(a: argparse.Namespace) -> int:
    run_dir = _run_dir(a.run)
    game = _game(run_dir)
    client = ConsoleClient(game.console_path, game.log_path, game.exit_code)
    t = a.timeout
    try:
        if a.ctl == "state":
            reply = client.send("c", timeout_s=t)
            st = console_mod.parse_state(reply.console)
            if a.json:
                print(json.dumps(st))
            else:
                _print_reply(reply, a.all)
            return 0 if st is not None else 1
        if a.ctl == "read":
            width = "half" if a.half else "byte" if a.byte else "word"
            reply = client.send(console_mod.read_command(a.addr, a.n, width), timeout_s=t)
            if a.json:
                print(json.dumps([["%08X" % k, v] for k, v in console_mod.parse_reads(reply.console)]))
            else:
                _print_reply(reply, a.all)
            return 0
        if a.ctl == "press":
            cmd = console_mod.press_command(a.buttons, a.polls, a.x, a.y)
            _print_reply(client.send(cmd, timeout_s=t), a.all)
            return 0
        if a.ctl == "wait":
            want = _scene_id(a.scene)
            deadline = time.monotonic() + a.wait_timeout
            last = None
            while time.monotonic() < deadline:
                st = console_mod.parse_state(client.send("c", timeout_s=t).console)
                if st is not None:
                    last = st
                    if st.get("scene") == want:
                        print("scene 0x%04X reached" % want)
                        return 0
                time.sleep(a.interval)
            print("timeout: scene 0x%04X not reached in %.0f s; last state %s" % (want, a.wait_timeout, last))
            return 1
        if a.ctl == "shot":
            reply = client.send("shot" + (f" {a.name}" if a.name else ""), timeout_s=t)
            _print_reply(reply, a.all)
            for ln in reply.console:
                m = console_mod.RE_SHOT.match(ln)
                if m and "unavailable" not in ln:
                    png = shots.wait_and_convert(Path(m.group(1)))
                    print(png if png else "no frame was captured")
                    return 0 if png else 1
            return 1
        if a.ctl == "bookmark":
            _print_reply(client.send("bookmark " + " ".join(a.note) if a.note else "bookmark", timeout_s=t), a.all)
            return 0
        if a.ctl == "cover":
            _print_reply(client.send("cover", timeout_s=t), a.all)
            return 0
        if a.ctl == "dump":
            target = Path(a.path)
            if not target.is_absolute():
                target = run_dir / target
            _print_reply(client.send(f"dump {target}", timeout_s=max(t, 30.0)), a.all)
            return 0
        if a.ctl == "quit":
            code = client.quit(a.code, wait_s=a.quit_timeout, timeout_s=t)
            if code is None:
                print(f"the game did not exit within {a.quit_timeout:.0f} s", file=sys.stderr)
                return 1
            shots.convert_dir(run_dir / "shots")
            print(f"exit code {code}")
            if game.save_unchanged() is False:
                print("FAIL: the source save changed during the run", file=sys.stderr)
                return 1
            return 0
        if a.ctl == "raw":
            _print_reply(client.send(" ".join(a.line), timeout_s=t), a.all)
            return 0
    except ConsoleError as e:
        print(f"ogretest ctl: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"ogretest ctl: {e}", file=sys.stderr)
        return 2
    return 2


def cmd_stop(a: argparse.Namespace) -> int:
    run_dir = _run_dir(a.run)
    game = _game(run_dir)
    if game.exit_code() is None:
        game.kill()
        print(f"stopped; exit code {game.exit_code()}")
    else:
        print(f"already ended; exit code {game.exit_code()}")
    shots.convert_dir(run_dir / "shots")
    if game.save_unchanged() is False:
        print("FAIL: the source save changed during the run", file=sys.stderr)
        return 1
    return 0


# --- replay / determinism / run ---------------------------------------------------

def _spec(a: argparse.Namespace) -> runner.ReplaySpec:
    try:
        spec = runner.spec_from_target(a.target, save=a.save, gpu=a.gpu)
    except (FileNotFoundError, manifest_mod.ManifestError) as e:
        raise SystemExit(f"ogretest: {e}")
    if a.wait_polls is not None:
        spec.wait_polls = a.wait_polls
    if a.hang_s:
        spec.hang_s = a.hang_s
    if a.timeout_s:
        spec.timeout_s = a.timeout_s
    spec.extra_env.update(launcher.parse_env_pairs(a.env))
    return spec


def cmd_replay(a: argparse.Namespace) -> int:
    spec = _spec(a)
    root = paths.new_run_root(f"replay-{spec.name}")
    print(f"replay {spec.name}: {paths.rel(spec.recording)} -> {paths.rel(root)}", flush=True)
    r = runner.replay_once(spec, root / spec.name, verbose=a.verbose)
    return _finish([r], "replay", root)


def cmd_determinism(a: argparse.Namespace) -> int:
    spec = _spec(a)
    root = paths.new_run_root(f"determinism-{spec.name}")
    print(f"determinism {spec.name}: {a.runs} run(s) -> {paths.rel(root)}", flush=True)
    results, lines = runner.determinism(spec, a.runs, root, verbose=a.verbose, jobs=a.jobs)
    return _finish(results, "determinism", root, lines)


def cmd_run(a: argparse.Namespace) -> int:
    root = paths.new_run_root(f"run-{a.set}")
    print(f"run --set {a.set} -> {paths.rel(root)}", flush=True)
    results, extra = runner.run_set(a.set, root, verbose=a.verbose, jobs=a.jobs, gpu=a.gpu)
    return _finish(results, a.set, root, extra)


# --- promote / sweep / cover-trend -------------------------------------------------

def cmd_promote(a: argparse.Namespace) -> int:
    try:
        code, lines = promote_mod.promote(Path(a.session).resolve(), a.name, until=a.until, xfail=a.xfail,
                                          force=a.force, sets=a.set, note=a.note, runs=a.runs,
                                          save_ref=a.save_ref)
    except promote_mod.PromoteError as e:
        print(f"ogretest promote: {e}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return code


def cmd_sweep(a: argparse.Namespace) -> int:
    only = [int(x, 16) for x in a.only.split(",")] if a.only else None
    root = paths.new_run_root("sweep")
    print(f"sweep -> {paths.rel(root)}", flush=True)
    print(sweep_mod.CAVEAT, flush=True)
    results, lines = sweep_mod.sweep(root, jobs=a.jobs, exit_after_ms=a.exit_after_ms, speed=a.speed,
                                     only=only, write_baseline=a.baseline)
    code = _finish(results, "sweep", root, lines)
    return 0 if a.baseline and code == 1 else code


def cmd_cover_trend(a: argparse.Namespace) -> int:
    root = paths.new_run_root("cover")
    code, lines = cover.cover_trend(root, test=a.test, exit_after_ms=a.exit_after_ms, write=not a.no_write)
    print("\n".join(lines))
    return code


# --- parser ----------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ogretest", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>")

    p = sub.add_parser("launch", help="start the game in a fresh run folder and print the folder",
                       description="Start the game with a fresh OGRE_PREF_DIR, a console file, a shot folder, "
                                   "run.log and recording.jsonl inside debug/out/test-runs/<run-id>/, then return. "
                                   "Pass extra NAME=VALUE environment after `--`.")
    p.add_argument("--save", help="save file: a path, or a name inside OGRE_TEST_SAVES")
    p.add_argument("--speed", type=int, help="OGRE_SPEED (1..64)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--headless", action="store_true", help="the headless build (default)")
    g.add_argument("--gpu", action="store_true", help="the GPU build (build-dist, or OGRE_TEST_EXE_GPU)")
    p.add_argument("--exe", help="explicit executable")
    p.add_argument("--record", action="store_true", help="record input to recording.jsonl (the default)")
    p.add_argument("--no-record", action="store_true", help="do not record input")
    p.add_argument("--replay", help="replay this recording (OGRE_INPUT_REPLAY); its header speed is pinned")
    p.add_argument("--replay-exit", action="store_true", help="exit when the replay ends (OGRE_REPLAY_EXIT=1)")
    p.add_argument("--run-dir", help="use this run folder instead of a new one")
    p.add_argument("--exit-after-ms", type=int, help="bound the run (OGRE_EXIT_AFTER_MS)")
    p.add_argument("--scene", help="OGRE_SCENE (taints a recording)")
    p.add_argument("env", nargs="*", help="NAME=VALUE pairs after --")
    p.set_defaults(func=cmd_launch)

    p = sub.add_parser("ctl", help="send one console command to a launched game",
                       description="Write <command> and `echo <id>` to the run's console file atomically, then "
                                   "print the run.log lines up to `[console] echo <id>`. Numbers given here are "
                                   "decimal unless stated; the tool converts to the console's hex. `w` and `load` "
                                   "are never sent.")
    p.add_argument("--run", help="run folder printed by `launch` (default: OGRE_TEST_RUN, else the newest run)")
    p.add_argument("--timeout", type=float, default=10.0, help="seconds to wait for each reply (default 10)")
    p.add_argument("--all", action="store_true", help="print every log line of the reply, not only [console] lines")
    cs = p.add_subparsers(dest="ctl", required=True, metavar="<console command>")
    q = cs.add_parser("state", help="scene, pending, descriptor, mask, step, next (console `c`)")
    q.add_argument("--json", action="store_true")
    q = cs.add_parser("read", help="read words (r), halfwords (--half, rh) or bytes (--byte, rb)")
    q.add_argument("addr", help="guest address, hex")
    q.add_argument("n", nargs="?", type=int, default=1, help="count, decimal (default 1)")
    q.add_argument("--half", action="store_true")
    q.add_argument("--byte", action="store_true")
    q.add_argument("--json", action="store_true")
    q = cs.add_parser("press", help="hold buttons for N polls: press start 10, press a+z 4, press none 60 -1 0")
    q.add_argument("buttons", help="+-joined: " + ",".join(console_mod.BUTTONS))
    q.add_argument("polls", type=int, help="polls, decimal")
    q.add_argument("x", nargs="?", type=float, help="stick x, -1..1")
    q.add_argument("y", nargs="?", type=float, help="stick y, -1..1")
    q = cs.add_parser("wait", help="poll the scene until it equals --scene (a client-side loop over `c`)")
    q.add_argument("--scene", required=True, help="scene id in hex (0x05) or a name from OGRE_SCENE's table")
    q.add_argument("--timeout", dest="wait_timeout", type=float, default=60.0, help="seconds (default 60)")
    q.add_argument("--interval", type=float, default=0.25, help="seconds between polls")
    q = cs.add_parser("shot", help="capture the presented frame and print the PNG path (GPU build only)")
    q.add_argument("name", nargs="?")
    q = cs.add_parser("bookmark", help="write a mark line into the recording")
    q.add_argument("note", nargs="*")
    cs.add_parser("cover", help="print the functions entered so far (needs OGRE_COVER=1)")
    q = cs.add_parser("dump", help="write the 8 MiB RDRAM image (relative paths land in the run folder)")
    q.add_argument("path")
    q = cs.add_parser("quit", help="flush the recording and exit with <code>; prints the exit code")
    q.add_argument("code", type=int, nargs="?", default=0, help="exit code, decimal 0..255 (default 0)")
    q.add_argument("--wait", dest="quit_timeout", type=float, default=30.0, help="seconds to wait for the exit")
    q = cs.add_parser("raw", help="send a console line as is (not w or load)")
    q.add_argument("line", nargs="+")
    p.set_defaults(func=cmd_ctl)

    p = sub.add_parser("stop", help="end a launched game and check its source save",
                       description="Terminate the game of a run folder (if it still runs), convert its captures, "
                                   "and fail when the source save changed.")
    p.add_argument("--run", help="run folder (default: OGRE_TEST_RUN, else the newest run)")
    p.set_defaults(func=cmd_stop)

    def replay_args(q: argparse.ArgumentParser) -> None:
        q.add_argument("target", help="a test name (tests/manifests/<name>.toml), a recording.jsonl, "
                                      "or a folder holding recording.jsonl + start.sav")
        q.add_argument("--save", help="override the save (path or name inside OGRE_TEST_SAVES)")
        q.add_argument("--gpu", action="store_true", help="use the GPU build")
        q.add_argument("--wait-polls", type=int, help="OGRE_REPLAY_WAIT_POLLS (default 1800)")
        q.add_argument("--hang-s", type=float, default=0.0, help="hang limit in seconds (default: from the recording)")
        q.add_argument("--timeout-s", type=float, default=0.0, help="overall limit in seconds (default: from the recording)")
        q.add_argument("--verbose", "-v", action="store_true", help="print [replay] lines as they arrive")
        q.add_argument("env", nargs="*", help="NAME=VALUE pairs after --")

    p = sub.add_parser("replay", help="replay one recording or test",
                       description="Replay a recording with OGRE_INPUT_REPLAY and OGRE_REPLAY_EXIT=1, OGRE_SPEED "
                                   "pinned to its header, a fresh settings folder and a copy of its save. Writes "
                                   "junit.xml and summary.txt under debug/out/test-runs/<run-id>/.")
    replay_args(p)
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("determinism", help="replay one recording N times and compare the runs",
                       description="Replay a recording N times. Reports, per run, whether it ended ok and the first "
                                   "differing key, and compares the recordings the replays wrote (poll counts per "
                                   "segment).")
    replay_args(p)
    p.add_argument("--runs", "-n", type=int, default=10, help="number of replays (default 10)")
    p.add_argument("--jobs", "-j", type=int, default=1, help="parallel runs (default 1)")
    p.set_defaults(func=cmd_determinism)

    p = sub.add_parser("run", help="run a test set and write junit.xml and summary.txt",
                       description="smoke: boot to the title headless and check the log, plus the tests whose "
                                   "manifest lists `smoke`. all: every test once. nightly: the boot check, every "
                                   "test twice, and the scene sweep against its baseline.")
    p.add_argument("--set", choices=manifest_mod.SETS, default="all")
    p.add_argument("--jobs", "-j", type=int, default=1, help="parallel runs (default 1)")
    p.add_argument("--gpu", action="store_true", help="use the GPU build")
    p.add_argument("--verbose", "-v", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("promote", help="turn a tracked session into a test",
                       description=promote_mod.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("session", help="session folder (recording.jsonl + start/start.sav)")
    p.add_argument("--name", required=True, help="test name: lowercase letters, digits, . _ -")
    p.add_argument("--until", help="cut the recording at a bookmark: bookmark:K")
    p.add_argument("--xfail", action="store_true", help="the test records a known bug: 3 of 3 replays must end with the same MISMATCH")
    p.add_argument("--force", action="store_true", help="promote a tainted or replayable:false recording")
    p.add_argument("--set", action="append", choices=("smoke",), help="add the test to a set (smoke)")
    p.add_argument("--note", default="", help="one line describing what the test covers")
    p.add_argument("--save-ref", help="name a save in OGRE_TEST_SAVES (same bytes as the session's start save) "
                                      "instead of copying start.sav into tests/")
    p.add_argument("--runs", type=int, default=3, help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_promote)

    p = sub.add_parser("sweep", help="boot each scene id with OGRE_SCENE and compare with the baseline",
                       description=sweep_mod.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--baseline", action="store_true", help=f"write the results to {paths.rel(sweep_mod.BASELINE)}")
    p.add_argument("--jobs", "-j", type=int, default=1, help="parallel runs (default 1)")
    p.add_argument("--exit-after-ms", type=int, default=12000, help="OGRE_EXIT_AFTER_MS per scene (default 12000)")
    p.add_argument("--speed", type=int, default=4, help="OGRE_SPEED (default 4)")
    p.add_argument("--only", help="comma-separated hex ids, e.g. 0x04,0x07")
    p.set_defaults(func=cmd_sweep)

    p = sub.add_parser("cover-trend", help="measure execution coverage and append it to the trend file",
                       description=cover.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--test", help="replay this test with OGRE_COVER=1 instead of a bounded boot")
    p.add_argument("--exit-after-ms", type=int, default=30000, help="length of the boot route (default 30000)")
    p.add_argument("--no-write", action="store_true", help="measure only; do not change the trend file")
    p.set_defaults(func=cmd_cover_trend)
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = build_parser()
    # Everything after a bare `--` is NAME=VALUE environment for the game.
    env: list[str] = []
    if "--" in argv:
        k = argv.index("--")
        argv, env = argv[:k], argv[k + 1:]
    a = ap.parse_args(argv)
    if hasattr(a, "env"):
        a.env = list(getattr(a, "env") or []) + env
    elif env:
        ap.error("this command takes no environment after --")
    try:
        return a.func(a)
    except (LaunchError, promote_mod.PromoteError) as e:
        print(f"ogretest: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        n = launcher.kill_all()
        print(f"ogretest: interrupted; ended {n} running game(s)", file=sys.stderr)
        return 130
