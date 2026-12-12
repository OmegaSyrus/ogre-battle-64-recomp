"""Replay runs: one replay, the determinism measurement, and test sets.

A replay launches the game with `OGRE_INPUT_REPLAY=<recording>` and
`OGRE_REPLAY_EXIT=1`, pins `OGRE_SPEED` to the recording header's speed, and
watches `run.log`:

- `[replay] progress seg=<i>/<N>` resets the hang timer. No progress for
  `hang_s` seconds is a hang; the runner asks the console for the state (`c`),
  kills the game and reports the last segment.
- An overall `timeout_s` bounds the run.
- Exit code 0 with `[replay] ok` passes. Exit code 3 is a mismatch, described by
  the `[replay] MISMATCH` line. Any other exit is a crash; `error.log` from the
  run's settings folder is copied into the run folder.
- The source save is hashed before and after; a change fails the test.

Each run gets a fresh folder (see `launcher`), so runs can go in parallel.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import audio as audio_mod
from . import launcher, manifest as manifest_mod, paths, recording, report, shots
from .console import ConsoleClient, ConsoleError
from .launcher import GameRun, LaunchConfig, LaunchError, LogTail, Skip
from .replay_model import DEFAULT_WAIT_BOUND

RE_START = re.compile(r"^\[replay\] start segments=(\d+)")
RE_PROGRESS = re.compile(r"^\[replay\] progress seg=(\d+)/(\d+)")
RE_OK = re.compile(r"^\[replay\] ok segments=(\d+) polls=(\d+)")
RE_MISMATCH = re.compile(r"^\[replay\] MISMATCH seg=(\d+) kind=(\w+) key=(\S+) expected=(\S*) "
                         r"live=(\S*) held=(\d+) polls=(\d+)")
RE_WARN = re.compile(r"^\[replay\] warn (.*)$")
RE_ERROR = re.compile(r"^\[replay\] error (.*)$")
RE_DL = re.compile(r"^\[replay\] dl seg=(\d+) (match|differ|skipped)\b(.*)$")
RE_CRASH = re.compile(r"\[crash\]")

EXIT_OK, EXIT_MISMATCH, EXIT_BAD_RECORDING = 0, 3, 4
POLLS_PER_SECOND = 60.0


@dataclass
class ReplaySpec:
    name: str
    recording: Path
    save: Path | None
    xfail: bool = False
    gpu: bool = False
    wait_polls: int | None = None
    hang_s: float = 0.0
    timeout_s: float = 0.0
    extra_env: dict[str, str] = field(default_factory=dict)
    replay_cmd: str = ""
    expect: str = ""            # xfail: the failure signature recorded at promote time
    dl_strict: bool = False     # OGRE_REPLAY_DL=strict
    audio: audio_mod.AudioSpec = field(default_factory=audio_mod.AudioSpec)


def derive_limits(rec: recording.Recording, wait_polls: int | None) -> tuple[float, float]:
    """Hang and overall limits from the recording, in wall seconds.

    Polls arrive about once per VI retrace (60 Hz) times the speed. The longest
    segment plus the wait bound is the longest a correct replay can go without
    a progress line; boot adds up to a minute before segment 0.
    """
    speed = max(rec.speed or 1.0, 1.0)
    rate = POLLS_PER_SECOND * speed
    wb = wait_polls if wait_polls is not None else DEFAULT_WAIT_BOUND
    hang = (rec.max_segment_polls() + wb) / rate * 1.5 + 60.0
    total = (rec.total_polls() + wb) / rate * 2.0 + 180.0
    return max(hang, 90.0), max(total, hang + 30.0)


def spec_from_manifest(m: manifest_mod.Manifest, gpu: bool = False) -> ReplaySpec:
    return ReplaySpec(name=m.name, recording=m.recording_path(), save=m.save_path(), xfail=m.xfail,
                      gpu=gpu or m.renderer == "rt64", wait_polls=m.wait_polls or None,
                      hang_s=m.hang_s, timeout_s=m.timeout_s, expect=m.expect,
                      dl_strict=m.dl == "strict", audio=m.audio_spec(),
                      replay_cmd=f"{paths.tool_cmd('replay', m.name)}  (or: make test-replay R={m.name})")


def spec_from_target(target: str, save: str | None = None, gpu: bool = False) -> ReplaySpec:
    """A test name (tests/manifests/<name>.toml) or a recording path."""
    m = manifest_mod.find(target)
    if m is not None:
        spec = spec_from_manifest(m, gpu)
        if save:
            spec.save = paths.resolve_save(save)
        return spec
    p = Path(target)
    if not p.is_absolute():
        p = (Path.cwd() / p) if (Path.cwd() / p).exists() else paths.ROOT / p
    if p.is_dir():
        p = p / "recording.jsonl"
    if not p.is_file():
        raise FileNotFoundError(f"no test named {target!r} in {paths.rel(paths.MANIFESTS)} "
                                f"and no recording at {p}")
    sv = paths.resolve_save(save) if save else None
    if sv is None:
        for cand in (p.parent / "start.sav", p.parent / "start" / "start.sav"):
            if cand.is_file():
                sv = cand
                break
    name = p.parent.name if p.name == "recording.jsonl" else p.stem
    cmd = paths.tool_cmd("replay", paths.rel(p)) + (f" --save {paths.rel(sv)}" if sv else "")
    return ReplaySpec(name=name, recording=p, save=sv, gpu=gpu, replay_cmd=cmd)


def _say(verbose: bool, text: str) -> None:
    if verbose:
        print(text, flush=True)


def query_state(game: GameRun, timeout_s: float = 3.0) -> str:
    """The console's `c` line, or why it could not be read."""
    client = ConsoleClient(game.console_path, game.log_path, game.exit_code)
    try:
        reply = client.send("c", timeout_s=timeout_s, retries=0)
    except ConsoleError as e:
        return f"state unavailable: {e}"
    for ln in reply.console:
        if "scene=" in ln:
            return ln.replace("[console] ", "state at kill: ")
    return "state unavailable: no `c` line"


def replay_once(spec: ReplaySpec, run_dir: Path, verbose: bool = False,
                exe: Path | None = None, rom: Path | None = None) -> report.TestResult:
    t0 = time.monotonic()
    res = report.TestResult(name=spec.name, status="error", run_dir=paths.rel(run_dir),
                            replay_cmd=spec.replay_cmd)
    try:
        rec = recording.load(spec.recording)
    except (OSError, recording.RecordingError) as e:
        res.kind, res.message = "recording", str(e)
        return res
    if not rec.segments:
        res.kind, res.message = "recording", "the recording has no segments"
        return res
    exe = exe or paths.exe_path(spec.gpu)
    rom = rom or paths.rom_path()
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        launcher.check_prereqs(exe, rom, spec.save)
    except Skip as e:
        res.status, res.kind, res.message = "skip", "skip", str(e)
        return res
    # The run folder keeps the recording it replayed.
    src = run_dir / "replay-source.jsonl"
    shutil.copyfile(spec.recording, src)
    hang_s, timeout_s = derive_limits(rec, spec.wait_polls)
    hang_s = spec.hang_s or hang_s
    timeout_s = spec.timeout_s or timeout_s
    extra = dict(spec.extra_env)
    if spec.dl_strict:
        extra["OGRE_REPLAY_DL"] = "strict"
    extra.update(audio_mod.env(spec.audio, run_dir))
    cfg = LaunchConfig(run_dir=run_dir, exe=exe, rom=rom, save=spec.save, speed=rec.speed,
                       record=True, replay=src, replay_exit=True, wait_polls=spec.wait_polls,
                       extra_env=extra, label=spec.name)
    if rec.speed is None:
        res.details.append("the header has no speed; OGRE_SPEED is not pinned")
    try:
        game = launcher.launch(cfg)
    except Skip as e:
        res.status, res.kind, res.message = "skip", "skip", str(e)
        return res
    except LaunchError as e:
        res.kind, res.message = "launch", str(e)
        return res

    tail = LogTail(game.log_path)
    last_progress = time.monotonic()
    start = last_progress
    seen_start = ok_line = None
    mm: re.Match | None = None
    last_seg = -1
    stop_reason = ""
    warns: list[str] = []
    crash_lines: list[str] = []
    dl_counts = {"match": 0, "differ": 0, "skipped": 0}
    dl_differs: list[str] = []

    def dl_line(ln: str) -> bool:
        m = RE_DL.match(ln)
        if not m:
            return False
        dl_counts[m.group(2)] += 1
        if m.group(2) == "differ" and len(dl_differs) < 5:
            dl_differs.append(ln)
        return True

    try:
        while True:
            for ln in tail.read():
                if RE_START.match(ln):
                    seen_start = ln
                    last_progress = time.monotonic()
                elif (m := RE_PROGRESS.match(ln)):
                    last_seg = int(m.group(1))
                    last_progress = time.monotonic()
                    _say(verbose, f"  {spec.name}: {ln}")
                elif RE_OK.match(ln):
                    ok_line = ln
                    _say(verbose, f"  {spec.name}: {ln}")
                elif (m := RE_MISMATCH.match(ln)):
                    mm = m
                    _say(verbose, f"  {spec.name}: {ln}")
                elif RE_WARN.match(ln) or RE_ERROR.match(ln):
                    warns.append(ln)
                    _say(verbose, f"  {spec.name}: {ln}")
                elif dl_line(ln):
                    _say(verbose, f"  {spec.name}: {ln}")
                elif RE_CRASH.search(ln) and len(crash_lines) < 12:
                    crash_lines.append(ln)
            if game.exit_code() is not None:
                break
            now = time.monotonic()
            if now - last_progress > hang_s:
                stop_reason = "hang"
                break
            if now - start > timeout_s:
                stop_reason = "timeout"
                break
            time.sleep(0.2)
        state_line = ""
        if stop_reason:
            state_line = query_state(game)
            game.kill()
        else:
            game.wait(10.0)
    finally:
        if game.exit_code() is None:
            game.kill()
    for ln in tail.read() + tail.flush_partial():
        if RE_OK.match(ln):
            ok_line = ln
        elif (m := RE_MISMATCH.match(ln)):
            mm = m
        elif RE_START.match(ln):
            seen_start = ln
        elif RE_WARN.match(ln) or RE_ERROR.match(ln):
            warns.append(ln)
        elif dl_line(ln):
            pass
        elif RE_CRASH.search(ln) and len(crash_lines) < 12:
            crash_lines.append(ln)

    code = game.exit_code()
    res.exit_code = code
    res.duration_s = time.monotonic() - t0
    res.details.extend(warns)
    if any(dl_counts.values()):
        res.properties.update({f"dl_{k}": str(v) for k, v in dl_counts.items()})
        res.details.append("display-list checks: %d match, %d differ, %d skipped%s" % (
            dl_counts["match"], dl_counts["differ"], dl_counts["skipped"],
            "" if spec.dl_strict else " (a difference fails the test only with dl = \"strict\")"))
        res.details.extend(dl_differs)
    reason = launcher.collect_error_log(run_dir)
    if reason:
        res.details.append(f"error.log ({reason}): {paths.rel(run_dir / 'error.log')}")
    shots.convert_dir(run_dir / "shots")

    if stop_reason:
        res.status, res.kind = "fail", stop_reason
        what = (f"no [replay] progress for {hang_s:.0f} s" if stop_reason == "hang"
                else f"the run exceeded {timeout_s:.0f} s")
        res.seg = last_seg if last_seg >= 0 else None
        where = (f"last segment {last_seg}/{len(rec.segments)}" if last_seg >= 0
                 else "before segment 0")
        res.message = f"{stop_reason}: {what}; {where}"
        res.details.append("the runner killed the game (the exit code is the kill's)")
        if not seen_start:
            res.details.append("the executable printed no [replay] line: does it support OGRE_INPUT_REPLAY?")
        if state_line:
            res.details.append(state_line)
    elif code == EXIT_OK and ok_line:
        res.status, res.kind, res.message = "pass", "ok", ok_line.replace("[replay] ", "")
    elif code == EXIT_MISMATCH and mm:
        res.status, res.kind = "fail", "mismatch"
        res.seg, res.mismatch_kind, res.key = int(mm.group(1)), mm.group(2), mm.group(3)
        res.expected, res.live = mm.group(4), mm.group(5)
        res.held, res.polls = int(mm.group(6)), int(mm.group(7))
        if res.mismatch_kind == "timeout" and res.seg + 1 < len(rec.segments):
            res.details.append("waiting for segment %d: %s" % (res.seg + 1,
                               recording.format_sig(rec.segments[res.seg + 1].sig)))
        elif 0 <= res.seg < len(rec.segments):
            res.details.append("segment %d expects %s" % (res.seg, recording.format_sig(rec.segments[res.seg].sig)))
    elif code == EXIT_MISMATCH:
        res.status, res.kind, res.message = "fail", "mismatch", "exit code 3 without a [replay] MISMATCH line"
    elif code == EXIT_BAD_RECORDING and any(RE_ERROR.match(w) for w in warns):
        res.status, res.kind = "error", "recording"
        res.message = next(w for w in warns if RE_ERROR.match(w)).replace("[replay] ", "the player refused the recording: ")
    elif code == EXIT_OK:
        res.status, res.kind = "fail", "exit"
        res.message = ("exit code 0 without [replay] ok" if seen_start else
                       "exit code 0 and no [replay] line at all: does this executable support "
                       "OGRE_INPUT_REPLAY?")
    else:
        res.status, res.kind = "fail", "crash"
        res.message = f"the game exited with code {code}" + (" (0x%08X)" % (code & 0xFFFFFFFF) if code and code > 255 else "")
        res.details.extend(crash_lines)
        if last_seg >= 0:
            res.seg = last_seg
    audio_mod.evaluate(spec.audio, run_dir, res)
    unchanged = game.save_unchanged()
    if unchanged is False:
        res.status, res.kind = "fail", "save-changed"
        res.message = f"the source save {game.info.get('save_source')} changed during the run"
    if spec.xfail:
        apply_xfail(res, spec.expect)
    return res


def failure_signature(res: report.TestResult) -> str:
    """The identity of a replay mismatch, for xfail tests: kind, segment, key.
    Empty for anything that is not a `[replay] MISMATCH` (hang, crash, exit)."""
    if res.status != "fail" or res.kind != "mismatch" or res.seg is None or not res.key:
        return ""
    return f"mismatch kind={res.mismatch_kind} seg={res.seg} key={res.key}"


def apply_xfail(res: report.TestResult, expect: str) -> None:
    """Map the result of an xfail test. Only the recorded mismatch is the
    expected failure; a pass is `xpass`; a hang, a crash, an unexpected exit or
    a different mismatch stays `fail`."""
    if res.status == "pass":
        res.status = "xpass"
        res.details.insert(0, "xfail test passed: the bug it records no longer reproduces")
        return
    got = failure_signature(res)
    if got and (got == expect or not expect):
        res.status = "xfail"
        if not expect:
            res.details.insert(0, "the manifest names no expected mismatch (`expect`); any mismatch counts")
    elif res.status == "fail":
        res.details.insert(0, f"xfail test failed differently: expected `{expect or 'a mismatch'}`, "
                              f"got `{got or res.kind}`")


# --- determinism ---------------------------------------------------------------

def determinism(spec: ReplaySpec, runs: int, run_root: Path, verbose: bool = False,
                jobs: int = 1) -> tuple[list[report.TestResult], list[str]]:
    """Replay one recording `runs` times. Returns the results and report lines."""
    def one(k: int) -> report.TestResult:
        r = replay_once(spec, run_root / f"{spec.name}-r{k:02d}", verbose=verbose)
        r.name = f"{spec.name}#{k:02d}"
        print(f"  run {k:02d}: {r.status.upper()} {r.headline()} ({r.duration_s:.1f} s)", flush=True)
        return r

    results = launcher.pool_map(one, range(1, runs + 1), jobs)
    lines = determinism_lines(spec, results, run_root)
    return results, lines


def determinism_lines(spec: ReplaySpec, results: list[report.TestResult], run_root: Path) -> list[str]:
    ok = sum(r.status == "pass" for r in results)
    lines = [f"determinism {spec.name}: {ok}/{len(results)} replays ended with [replay] ok"]
    keys: dict[str, int] = {}
    for r in results:
        if r.key:
            keys[f"seg {r.seg} key {r.key}"] = keys.get(f"seg {r.seg} key {r.key}", 0) + 1
    if keys:
        lines.append("first divergent word, by count: " +
                     ", ".join(f"{k} x{n}" for k, n in sorted(keys.items(), key=lambda kv: -kv[1])))
    # The replays also recorded what the game received: compare them.
    try:
        src = recording.load(spec.recording)
    except (OSError, recording.RecordingError):
        return lines
    recs = []
    for r in results:
        folder = Path(r.run_dir)
        if not folder.is_absolute():
            folder = paths.ROOT / folder
        p = folder / "recording.jsonl"
        try:
            recs.append((r.name, recording.load(p)))
        except (OSError, recording.RecordingError):
            continue
    if not recs:
        lines.append("no replay wrote its own recording (OGRE_INPUT_RECORD), so per-segment poll counts "
                     "are not compared")
        return lines
    # The replay's own record merges consecutive segments with the same
    # signature and input, so its segment indexes differ from the player's
    # (cpp-deviations, round 2). Compare signature runs and poll totals instead.
    src_runs = recording.sig_runs(src)
    spread: dict[int, set[int]] = {i: {n} for i, (_, n) in enumerate(src_runs)}
    for name, rr in recs:
        runs_ = recording.sig_runs(rr)
        seq_a, seq_b = [k for k, _ in src_runs], [k for k, _ in runs_]
        if seq_a != seq_b:
            at = next((i for i, (x, y) in enumerate(zip(seq_a, seq_b)) if x != y), min(len(seq_a), len(seq_b)))
            lines.append(f"{name}: the signature sequence differs from the source at signature run {at} "
                         f"({len(seq_b)} run(s) recorded, {len(seq_a)} in the source; a transient state the "
                         f"replay skipped also shows here)")
            continue
        for i, (_, n) in enumerate(runs_):
            spread[i].add(n)
    varied = {i: v for i, v in sorted(spread.items()) if len(v) > 1}
    if varied:
        lines.append("signature runs whose poll count varied (source and replays): " +
                     ", ".join(f"run {i} ({recording.sig_label(src_runs[i][0])}): {min(v)}..{max(v)}"
                               for i, v in list(varied.items())[:20]) +
                     (" ..." if len(varied) > 20 else ""))
    else:
        lines.append("every signature run has the same poll count in the source and in each replay")
    return lines


# --- test sets ---------------------------------------------------------------

def boot_title_check(run_dir: Path, exit_after_ms: int = 20000, exe: Path | None = None) -> report.TestResult:
    """Smoke: boot headless straight to the title (`OGRE_SCENE=title`), bounded,
    and judge the log with `tools/runlog.py --check`."""
    t0 = time.monotonic()
    res = report.TestResult(name="boot-title", status="error", classname="ogretest.smoke",
                            run_dir=paths.rel(run_dir),
                            replay_cmd=paths.tool_cmd("run", "--set", "smoke"))
    exe = exe or paths.exe_path(False)
    # The title plays music: the smoke run also requires audible audio in 0x04.
    title_audio = audio_mod.AudioSpec(mode="check", sound=["04"])
    cfg = LaunchConfig(run_dir=run_dir, exe=exe, rom=paths.rom_path(), record=False, console=False,
                       exit_after_ms=exit_after_ms, scene="title", label="boot-title",
                       extra_env=audio_mod.env(title_audio, run_dir))
    try:
        game, code, killed = launcher.run_bounded(cfg, exit_after_ms / 1000.0 + 60.0)
    except Skip as e:
        res.status, res.kind, res.message = "skip", "skip", str(e)
        return res
    except LaunchError as e:
        res.kind, res.message = "launch", str(e)
        return res
    if killed:
        res.details.append("the run did not end at OGRE_EXIT_AFTER_MS; killed")
    res.exit_code = code
    res.duration_s = time.monotonic() - t0
    verdict = run_runlog_check(game.log_path)
    text = game.log_path.read_text(encoding="utf-8", errors="replace")
    reached = bool(re.search(r"\[scene\][^\n]*id=0x0*4\b", text))
    res.details.extend(verdict[1][-3:])
    if code != 0:
        res.status, res.kind, res.message = "fail", "crash", f"exit code {code}"
    elif verdict[0] != 0:
        res.status, res.kind, res.message = "fail", "runlog", "tools/runlog.py --check failed"
    elif not reached:
        res.status, res.kind, res.message = "fail", "unreached", "the title scene 0x04 never became active"
    else:
        res.status, res.kind, res.message = "pass", "ok", "title reached; runlog --check passed"
    audio_mod.evaluate(title_audio, run_dir, res)
    return res


def run_runlog_check(log: Path) -> tuple[int, list[str]]:
    proc = subprocess.run([paths.interpreter(), str(paths.TOOLS / "runlog.py"), str(log), "--check"],
                          capture_output=True, text=True, errors="replace")
    return proc.returncode, proc.stdout.splitlines()


def run_set(set_name: str, run_root: Path, verbose: bool = False, jobs: int = 1,
            gpu: bool = False) -> tuple[list[report.TestResult], list[str]]:
    results: list[report.TestResult] = []
    extra: list[str] = []
    try:
        manifests = [m for m in manifest_mod.load_all() if m.in_set(set_name)]
    except manifest_mod.ManifestError as e:
        return [report.TestResult(name="manifests", status="error", kind="manifest", message=str(e))], extra
    if set_name in ("smoke", "nightly"):
        print("boot-title ...", flush=True)
        r = boot_title_check(run_root / "boot-title")
        print(f"  {r.status.upper()} {r.headline()}", flush=True)
        results.append(r)
    repeat = 2 if set_name == "nightly" else 1
    jobs_list = [(m, k) for m in manifests for k in range(1, repeat + 1)]
    if not jobs_list:
        extra.append(f"no manifest in {paths.rel(paths.MANIFESTS)} is in the `{set_name}` set")

    def one(item):
        m, k = item
        spec = spec_from_manifest(m, gpu)
        folder = run_root / (m.name if repeat == 1 else f"{m.name}-r{k}")
        r = replay_once(spec, folder, verbose=verbose)
        if repeat > 1:
            r.name = f"{m.name}#{k}"
        print(f"{r.status.upper():6s} {r.name}  {r.headline()} ({r.duration_s:.1f} s)", flush=True)
        return r

    results.extend(launcher.pool_map(one, jobs_list, jobs))
    if set_name == "nightly":
        from . import sweep
        sres, slines = sweep.sweep(run_root / "sweep", jobs=jobs, write_baseline=False)
        results.extend(sres)
        extra.extend(slines)
    return results, extra
