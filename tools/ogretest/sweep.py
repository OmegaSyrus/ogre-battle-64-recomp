"""The forced-scene boot sweep and its baseline.

Each scene id of the dispatcher's table (`D_800AF028`, 25 entries; id 0 is the
boot scene and cannot be forced) is booted on the headless build with
`OGRE_SCENE=<hex>` and `OGRE_EXIT_AFTER_MS`, and the log is judged by
`tools/runlog.py --check`. A scene gets one verdict:

- `pass`       exit 0, runlog --check passed, and the scene became active;
- `unreached`  exit 0 and the check passed, but the scene never became active;
- `fail`       runlog --check failed (crash line, stub call, unknown module, ...);
- `crash`      the process exited non-zero or did not end.

The verdicts are compared with `tests/baselines/sweep.json`. A scene that gets
worse than its baseline fails the sweep. A scene with no baseline entry keeps
its own verdict: `crash` or `fail` fails the sweep.

A forced scene enters without the pre-state a natural path builds (AGENTS.md
rule 9), so "forced scene X crashes" does not mean scene X is broken.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from . import launcher, paths, report
from .launcher import LaunchConfig, LaunchError, Skip

CAVEAT = ("Caveat (AGENTS.md rule 9): a forced scene enters without the pre-state a natural path "
          "builds, so \"forced scene X crashes\" does not mean scene X is broken. Read the sweep as a "
          "diff against its baseline.")
SCENE_COUNT = 25
RANK = {"pass": 0, "unreached": 1, "fail": 2, "crash": 3}
BASELINE = paths.BASELINES / "sweep.json"
RE_KSCENE = re.compile(r'\{\s*"([\w-]+)",\s*0x([0-9A-Fa-f]+)\s*\}')


def scene_ids() -> list[int]:
    return list(range(1, SCENE_COUNT))


def scene_names() -> dict[int, str]:
    """Names from `kScenes` in app/src/bank_overlays.cpp (the OGRE_SCENE table)."""
    names: dict[int, str] = {}
    src = paths.ROOT / "app" / "src" / "bank_overlays.cpp"
    try:
        text = src.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return names
    m = re.search(r"kScenes\[\]\s*=\s*\{(.*?)\};", text, re.S)
    if m:
        for name, hexid in RE_KSCENE.findall(m.group(1)):
            names[int(hexid, 16)] = name
    return names


def judge_log(log: Path) -> dict:
    """Run `tools/runlog.py --check --json` and return its summary plus the verdict."""
    proc = subprocess.run([paths.interpreter(), str(paths.TOOLS / "runlog.py"), str(log), "--check", "--json"],
                          capture_output=True, text=True, errors="replace")
    summary: dict = {}
    try:
        summary, end = json.JSONDecoder().raw_decode(proc.stdout.lstrip())
        tail = proc.stdout.lstrip()[end:].strip().splitlines()
    except (json.JSONDecodeError, ValueError):
        tail = proc.stdout.strip().splitlines()
    return {"check_code": proc.returncode, "check_line": tail[-1] if tail else "",
            "problems": summary.get("problems", {}), "scenes": [s.get("id") for s in summary.get("scenes", [])],
            "non_gfx_stubbed": summary.get("non_gfx_stubbed", 0)}


def sweep_one(sid: int, run_dir: Path, exit_after_ms: int, speed: int, exe: Path) -> dict:
    t0 = time.monotonic()
    cfg = LaunchConfig(run_dir=run_dir, exe=exe, rom=paths.rom_path(), record=False, console=False,
                       exit_after_ms=exit_after_ms, scene="0x%02X" % sid, speed=speed,
                       label="sweep-%02X" % sid)
    game, code, killed = launcher.run_bounded(cfg, exit_after_ms / 1000.0 + 60.0)
    j = judge_log(game.log_path)
    reason = launcher.collect_error_log(run_dir)
    text = game.log_path.read_text(encoding="utf-8", errors="replace")
    reached = (sid in j["scenes"]) or bool(re.search(r"forced scene 0x0*%X is active" % sid, text, re.I))
    if killed or code != 0:
        verdict = "crash"
    elif j["check_code"] != 0:
        verdict = "fail"
    elif not reached:
        verdict = "unreached"
    else:
        verdict = "pass"
    return {"verdict": verdict, "reached": reached, "exit": code, "killed": killed,
            "problems": {k: v for k, v in j["problems"].items() if v},
            "check": j["check_line"], "error_log": reason or "", "seconds": round(time.monotonic() - t0, 1),
            "run_dir": paths.rel(run_dir)}


def compare(current: dict[str, dict], base: dict | None,
            settings: dict | None = None) -> tuple[list[report.TestResult], list[str]]:
    settings = settings or {}
    names = scene_names()
    results: list[report.TestResult] = []
    lines: list[str] = []
    base_scenes = (base or {}).get("scenes", {})
    regressed = improved = 0
    for key in sorted(current, key=lambda k: int(k, 16)):
        cur = current[key]
        sid = int(key, 16)
        label = f"scene-{key}" + (f" ({names[sid]})" if sid in names else "")
        r = report.TestResult(name=label, status="pass", kind=cur["verdict"], classname="ogretest.sweep",
                              run_dir=cur.get("run_dir", ""), exit_code=cur.get("exit"),
                              duration_s=float(cur.get("seconds", 0.0)),
                              replay_cmd=paths.tool_cmd("sweep", "--only", key))
        b = base_scenes.get(key)
        if b is None:
            # With nothing to compare against, the scene's own verdict stands.
            if cur["verdict"] in ("crash", "fail"):
                r.status = "fail"
            r.message = f"{cur['verdict']} (no baseline entry)"
        else:
            bv, cv = b["verdict"], cur["verdict"]
            if RANK[cv] > RANK[bv]:
                r.status = "fail"
                r.message = f"regressed: {cv} (baseline: {bv})"
                regressed += 1
            elif RANK[cv] < RANK[bv]:
                r.message = f"improved: {cv} (baseline: {bv}); update with `sweep --baseline`"
                improved += 1
            else:
                r.message = f"{cv} (baseline: {bv})"
        if cur.get("problems"):
            r.details.append("problems: " + ", ".join(f"{k} {v}" for k, v in cur["problems"].items()))
        if cur.get("check"):
            r.details.append(cur["check"])
        if cur.get("error_log"):
            r.details.append(f"error.log: {cur['error_log']}")
        results.append(r)
    counts = {v: sum(c["verdict"] == v for c in current.values()) for v in RANK}
    lines.append("sweep: " + ", ".join(f"{n} {v}" for v, n in counts.items()) +
                 f" ({len(current)} scene(s))")
    if base is None:
        lines.append(f"no baseline at {paths.rel(BASELINE)}; write one with `sweep --baseline`")
    else:
        lines.append(f"against the baseline ({base.get('commit', '?')}, {base.get('utc', '?')}): "
                     f"{regressed} regressed, {improved} improved")
        for k in ("exit_after_ms", "speed"):
            if base.get(k) is not None and base.get(k) != settings.get(k):
                lines.append(f"note: the baseline was taken with {k}={base.get(k)}, this sweep used "
                             f"{settings.get(k)}")
    lines.append(CAVEAT)
    return results, lines



def sweep(run_root: Path, jobs: int = 1, exit_after_ms: int = 12000, speed: int = 4,
          only: list[int] | None = None, write_baseline: bool = False,
          exe: Path | None = None) -> tuple[list[report.TestResult], list[str]]:
    exe = exe or paths.exe_path(False)
    try:
        launcher.check_prereqs(exe, paths.rom_path(), None)
    except Skip as e:
        return [report.TestResult(name="sweep", status="skip", kind="skip", message=str(e),
                                  classname="ogretest.sweep")], [CAVEAT]
    ids = only or scene_ids()
    settings = {"exit_after_ms": exit_after_ms, "speed": speed}
    run_root.mkdir(parents=True, exist_ok=True)

    def one(sid: int) -> tuple[str, dict]:
        key = "0x%02X" % sid
        try:
            res = sweep_one(sid, run_root / ("scene-%02X" % sid), exit_after_ms, speed, exe)
        except (LaunchError, Skip) as e:
            res = {"verdict": "crash", "reached": False, "exit": None, "problems": {}, "check": str(e)}
        why = res.get("error_log") or res.get("check") or ""
        print(f"  scene {key}: {res['verdict']}" + (f" ({why})" if why else ""), flush=True)
        return key, res

    current = dict(launcher.pool_map(one, ids, jobs))
    base = None
    if BASELINE.is_file():
        try:
            base = json.loads(BASELINE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            base = None
    results, lines = compare(current, base, settings)
    (run_root / "sweep.json").write_text(json.dumps(_baseline_doc(current, exe, settings), indent=2) + "\n",
                                         encoding="utf-8")
    if write_baseline:
        doc = _baseline_doc(current, exe, settings)
        if only and base:
            merged = dict(base.get("scenes", {}))
            merged.update(current)
            doc["scenes"] = dict(sorted(merged.items(), key=lambda kv: int(kv[0], 16)))
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        lines.append(f"baseline written: {paths.rel(BASELINE)}")
    return results, lines


def _baseline_doc(current: dict[str, dict], exe: Path, settings: dict) -> dict:
    keep = ("verdict", "reached", "exit", "problems")
    return {"format": 1, "utc": paths.utc_iso(), "commit": paths.git_commit(),
            "exe": paths.rel(exe), "exe_sha256": paths.sha256_file(exe)[:16],
            "exit_after_ms": settings.get("exit_after_ms"), "speed": settings.get("speed"),
            "caveat": CAVEAT,
            "scenes": {k: {f: v[f] for f in keep if f in v}
                       for k, v in sorted(current.items(), key=lambda kv: int(kv[0], 16))}}
