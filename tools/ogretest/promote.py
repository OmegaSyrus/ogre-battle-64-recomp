"""Turn a tracked session (or any recording with its start save) into a test.

    promote <session-dir> --name N [--until bookmark:K] [--xfail] [--force]

The session folder is the one tracking writes (`<config>/sessions/<utc>-<id>/`):
`recording.jsonl` and `start/start.sav`. A recording folder with
`recording.jsonl` and `start.sav` side by side is accepted too.

Steps:

1. Refuse a recording that is tainted (console `w`, checkpoint `load`, a forced
   scene, a speed change) or marked `replayable:false`, unless `--force`.
2. Cut it at bookmark K when `--until bookmark:K` is given
   (`recording.trim_until_bookmark`).
3. Stage the recording and the save under the run folder and replay them three
   times. A normal test needs 3 of 3 `[replay] ok`; an `--xfail` test needs
   3 of 3 runs that end with the same `[replay] MISMATCH` (kind, segment and
   key). That mismatch is stored as `expect`, and at run time only it counts
   as the expected failure; a hang or a crash fails an xfail test.
4. Only then copy both files to `tests/recordings/<N>/` and write
   `tests/manifests/<N>.toml`. A refused promotion writes nothing under
   `tests/`. With `--save-ref <name>` the save is not copied: the manifest
   names a file in `OGRE_TEST_SAVES` with the same bytes, so a private save
   stays out of git.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Callable

from . import launcher, manifest as manifest_mod, paths, recording, report
from .runner import ReplaySpec, failure_signature, replay_once

RE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RE_UNTIL = re.compile(r"^bookmark:(\d+)$")


class PromoteError(RuntimeError):
    pass


def source_label(session: Path) -> str:
    """Where the test came from, without a local absolute path: the path
    inside the repository, or only the session folder's name."""
    rel = paths.rel(session)
    return rel if not Path(rel).is_absolute() else Path(session).name


def find_inputs(session: Path) -> tuple[Path, Path]:
    rec = session / "recording.jsonl"
    if not rec.is_file():
        raise PromoteError(f"no recording.jsonl in {session}")
    for cand in (session / "start" / "start.sav", session / "start.sav"):
        if cand.is_file():
            return rec, cand
    raise PromoteError(f"no start/start.sav (or start.sav) in {session}")


RE_ABS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]{1,2}[^\\/])")


def scrub_value(value: Any) -> Any:
    """An absolute path becomes its file name; anything else is kept."""
    if isinstance(value, str) and RE_ABS_PATH.match(value):
        return re.split(r"[\\/]", value.rstrip("\\/"))[-1]
    return value


def scrub_header_line(line: str) -> str:
    """Remove local absolute paths from a recording header before it is committed.

    The header's `save` and `env` values name the run folder (and so the
    machine's user and directory layout). Replay reads only `speed`, `renderer`
    and `audio` from the header, so the file name alone is kept.
    """
    obj = json.loads(line)
    if obj.get("t") != "header":
        return line
    if "save" in obj:
        obj["save"] = scrub_value(obj["save"])
    env = obj.get("env")
    if isinstance(env, dict):
        obj["env"] = {k: scrub_value(v) for k, v in env.items()}
    return recording.dumps_obj(obj)


def prepare_lines(rec: recording.Recording, until: str | None) -> tuple[list[str], dict]:
    if not until:
        lines, info = recording.serialize(rec), {"segments": len(rec.segments)}
    else:
        m = RE_UNTIL.match(until)
        if not m:
            raise PromoteError(f"--until {until!r}: the form is bookmark:K")
        try:
            lines, info = recording.trim_until_bookmark(rec, int(m.group(1)))
        except recording.TrimError as e:
            raise PromoteError(str(e)) from None
    if lines:
        lines = [scrub_header_line(lines[0])] + list(lines[1:])
    return lines, info


def check_recording(rec: recording.Recording, force: bool) -> list[str]:
    """Reasons to refuse; an empty list means the recording may be promoted."""
    reasons = []
    if not rec.replayable:
        reasons.append("the header says replayable:false (tracking was switched on mid-run)")
    if rec.tainted:
        why = ", ".join(sorted({str(t.get("reason", "?")) for t in rec.taints}))
        reasons.append(f"the recording is tainted ({why})")
    if force:
        return []
    return reasons


Verifier = Callable[[ReplaySpec, int], report.TestResult]


def promote(session: Path, name: str, until: str | None = None, xfail: bool = False,
            force: bool = False, sets: list[str] | None = None, note: str = "", runs: int = 3,
            run_root: Path | None = None, verify: Verifier | None = None,
            recordings_dir: Path | None = None, manifests_dir: Path | None = None,
            save_ref: str | None = None) -> tuple[int, list[str]]:
    """Returns (exit code, report lines). `verify` replaces the real replay in tests."""
    lines: list[str] = []
    recordings_dir = recordings_dir or paths.RECORDINGS
    manifests_dir = manifests_dir or paths.MANIFESTS
    if not RE_NAME.match(name):
        raise PromoteError(f"test name {name!r}: use lowercase letters, digits, '.', '_' and '-'")
    dest = recordings_dir / name
    man_path = manifests_dir / f"{name}.toml"
    if dest.exists() or man_path.exists():
        raise PromoteError(f"a test named {name!r} exists ({paths.rel(dest)} or {paths.rel(man_path)}); "
                           "remove it first")
    rec_path, save_path = find_inputs(session)
    if save_ref:
        ref = paths.saves_dir() / save_ref if save_ref == Path(save_ref).name else Path(save_ref)
        if not ref.is_file():
            raise PromoteError(f"--save-ref {save_ref}: no such file in {paths.rel(paths.saves_dir())}")
        if paths.sha256_file(ref) != paths.sha256_file(save_path):
            raise PromoteError(f"--save-ref {save_ref}: its bytes differ from the session's start save")
    try:
        rec = recording.load(rec_path)
    except recording.RecordingError as e:
        raise PromoteError(str(e)) from None
    reasons = check_recording(rec, force)
    if reasons:
        raise PromoteError("refused: " + "; ".join(reasons) + ". Use --force to promote it anyway.")
    if force and (rec.tainted or not rec.replayable):
        lines.append("warning: --force promotes a tainted or non-replayable recording")
    try:
        launcher.speed_env(rec.speed)
    except launcher.LaunchError as e:
        raise PromoteError(str(e)) from None
    out_lines, info = prepare_lines(rec, until)
    lines.extend(rec.warnings)

    root = run_root or paths.new_run_root(f"promote-{name}")
    stage = root / "stage" / name
    stage.mkdir(parents=True, exist_ok=True)
    recording.write_lines(stage / "recording.jsonl", out_lines)
    shutil.copyfile(save_path, stage / "start.sav")
    staged = recording.load(stage / "recording.jsonl")
    lines.append(f"staged {len(staged.segments)} segment(s), {staged.total_polls()} poll(s)"
                 + (f", cut at {until}" if until else "") + f" in {paths.rel(stage)}")

    spec = ReplaySpec(name=name, recording=stage / "recording.jsonl", save=stage / "start.sav",
                      xfail=False, replay_cmd=paths.tool_cmd("replay", paths.rel(stage / "recording.jsonl")))
    verify = verify or (lambda s, k: replay_once(s, root / f"verify-{k}", verbose=False))
    results = []
    for k in range(1, runs + 1):
        r = verify(spec, k)
        results.append(r)
        lines.append(f"  replay {k}/{runs}: {r.status.upper()} {r.headline()}")
    passed = sum(r.status == "pass" for r in results)
    failed = sum(r.status == "fail" for r in results)
    skipped = [r for r in results if r.status in ("skip", "error")]
    if skipped:
        lines.append(f"refused: a replay could not run ({skipped[0].message}); nothing was written")
        return 2, lines
    if xfail:
        sigs = [failure_signature(r) for r in results]
        if not all(sigs) or len(set(sigs)) != 1:
            lines.append(f"refused: an xfail test must end with the same [replay] MISMATCH (kind, segment, "
                         f"key) in {runs} of {runs} replays; got: " +
                         "; ".join(s or f"{r.status} {r.kind}" for s, r in zip(sigs, results)))
            return 1, lines
        expect = sigs[0]
    else:
        if passed != runs:
            lines.append(f"refused: {passed} of {runs} replays passed; a test must pass {runs} of {runs}")
            return 1, lines
        expect = ""

    dest.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(stage / "recording.jsonl", dest / "recording.jsonl")
    if not save_ref:
        shutil.copyfile(stage / "start.sav", dest / "start.sav")
    m = manifest_mod.Manifest(
        name=name, recording=paths.rel(dest / "recording.jsonl"),
        save="" if save_ref else paths.rel(dest / "start.sav"), save_name=Path(save_ref).name if save_ref else "",
        sets=list(sets or []), xfail=xfail, renderer=str(rec.header.get("renderer", "null")) or "null",
        note=note or str(info.get("note", "")), source=source_label(session), until=until or "",
        promoted_utc=paths.utc_iso(), promoted_commit=paths.git_commit(), expect=expect)
    if m.renderer not in ("null", "rt64"):
        m.renderer = "null"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    man_path.write_text(manifest_mod.dumps(m), encoding="utf-8")
    lines.append(f"promoted: {paths.rel(dest)}/ and {paths.rel(man_path)} "
                 f"({'xfail, ' if xfail else ''}{passed if not xfail else failed}/{runs})")
    if save_ref:
        lines.append(f"the test loads {save_ref} from OGRE_TEST_SAVES; no save was copied into tests/")
    else:
        lines.append("note: start.sav is a battery image; commit it only if the save may be public "
                     "(--save-ref keeps it out of the repository)")
    return 0, lines
