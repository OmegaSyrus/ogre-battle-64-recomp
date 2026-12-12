"""Coverage trend: one execution-coverage figure per build.

`cover-trend` runs the game with `OGRE_COVER=1` (a bounded boot by default, or a
replay of a named test), reads the run log with
`tools/recompcov.py --no-scan --json --log run.log`, and appends one JSON line
to `tests/baselines/coverage-trend.jsonl`:

    {"utc":..., "commit":..., "exe_sha256":..., "route":..., "executed_distinct":...,
     "executed_registered":..., "registered_addresses":..., "pct":..., "never_executed_modules":...}

A build is identified by the executable's hash. A second measurement of the same
build and route replaces that build's line instead of adding another.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from . import launcher, paths, runner
from .launcher import LaunchConfig, LaunchError, Skip

TREND = paths.BASELINES / "coverage-trend.jsonl"


def recompcov(log: Path) -> dict:
    proc = subprocess.run([paths.interpreter(), str(paths.TOOLS / "recompcov.py"), "--no-scan", "--json",
                           "--log", str(log)], capture_output=True, text=True, errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"recompcov.py failed ({proc.returncode}): {proc.stderr.strip()[-400:]}")
    return json.loads(proc.stdout)


def append_trend(entry: dict, trend: Path = TREND) -> str:
    """Add or replace this build's line. Returns "added" or "replaced"."""
    lines: list[str] = []
    action = "added"
    if trend.is_file():
        for ln in trend.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                old = json.loads(ln)
            except json.JSONDecodeError:
                lines.append(ln)
                continue
            if old.get("exe_sha256") == entry["exe_sha256"] and old.get("route") == entry["route"]:
                action = "replaced"
                continue
            lines.append(ln)
    lines.append(json.dumps(entry, separators=(",", ":")))
    trend.parent.mkdir(parents=True, exist_ok=True)
    trend.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return action


def cover_trend(run_root: Path, test: str | None = None, exit_after_ms: int = 30000,
                write: bool = True) -> tuple[int, list[str]]:
    exe = paths.exe_path(False)
    lines: list[str] = []
    run_dir = run_root / "cover"
    t0 = time.monotonic()
    try:
        if test:
            spec = runner.spec_from_target(test)
            spec.extra_env["OGRE_COVER"] = "1"
            res = runner.replay_once(spec, run_dir)
            if res.status == "skip":
                return 0, [f"SKIP: {res.message}"]
            lines.append(f"route: replay {spec.name}: {res.status} {res.headline()}")
            route = f"replay:{spec.name}"
            log = run_dir / "run.log"
        else:
            cfg = LaunchConfig(run_dir=run_dir, exe=exe, rom=paths.rom_path(), record=False, console=False,
                               exit_after_ms=exit_after_ms, extra_env={"OGRE_COVER": "1"}, label="cover")
            game, code, killed = launcher.run_bounded(cfg, exit_after_ms / 1000.0 + 60.0)
            if killed:
                lines.append("the run did not end at OGRE_EXIT_AFTER_MS; killed")
            route = f"boot-{exit_after_ms // 1000}s"
            log = game.log_path
            lines.append(f"route: {route}, exit code {game.exit_code()}")
    except Skip as e:
        return 0, [f"SKIP: {e}"]
    except LaunchError as e:
        return 2, [f"launch failed: {e}"]
    try:
        cov = recompcov(log)
    except (RuntimeError, json.JSONDecodeError) as e:
        return 1, lines + [str(e)]
    ex = cov.get("execution", {})
    if not ex or "error" in ex:
        return 1, lines + [f"no coverage in {paths.rel(log)}: {ex.get('error', 'no execution block')}"]
    entry = {
        "utc": paths.utc_iso(), "commit": paths.git_commit(), "exe": paths.rel(exe),
        "exe_sha256": paths.sha256_file(exe)[:16], "route": route,
        "executed_distinct": ex.get("executed_distinct"),
        "executed_registered": ex.get("executed_registered"),
        "registered_addresses": ex.get("registered_addresses"),
        "pct": round(float(ex.get("pct", 0.0)), 3),
        "never_executed_modules": len(cov.get("run", {}).get("never_executed", [])),
        "seconds": round(time.monotonic() - t0, 1),
    }
    lines.append(f"execution coverage {entry['pct']:.2f}% ({entry['executed_registered']}/"
                 f"{entry['registered_addresses']} registered addresses, {entry['executed_distinct']} distinct "
                 f"functions entered)")
    if write:
        action = append_trend(entry)
        lines.append(f"{action} the line for build {entry['exe_sha256']} in {paths.rel(TREND)}")
    (run_root / "coverage.json").write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    return 0, lines
