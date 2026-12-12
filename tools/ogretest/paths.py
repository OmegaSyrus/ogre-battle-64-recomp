"""Repository paths, environment defaults and run-folder creation.

Every path the framework uses is resolved here and passed on explicitly. No
module writes to a fixed temporary directory: run output goes under
`debug/out/test-runs/<run-id>/` (gitignored through `debug/out/`).

Environment:

- `OGRE_TEST_ROM`      the ROM (default `assets/ogre64.z64`).
- `OGRE_TEST_SAVES`    the directory that holds named saves (default `assets/saves/`).
- `OGRE_TEST_EXE`      the headless executable (default `build-null/ogrebattle64.exe`).
- `OGRE_TEST_EXE_GPU`  the GPU executable (default `build-dist/ogrebattle64.exe`).
- `OGRE_TEST_RUNS`     the run-output root (default `debug/out/test-runs`).
"""

from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
TOOLS = ROOT / "tools"
TESTS = ROOT / "tests"
RECORDINGS = TESTS / "recordings"
MANIFESTS = TESTS / "manifests"
BASELINES = TESTS / "baselines"

EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    p = Path(value)
    return p if p.is_absolute() else (ROOT / p)


def rom_path() -> Path:
    return _env_path("OGRE_TEST_ROM", ROOT / "assets" / "ogre64.z64")


def saves_dir() -> Path:
    return _env_path("OGRE_TEST_SAVES", ROOT / "assets" / "saves")


def exe_path(gpu: bool = False) -> Path:
    if gpu:
        return _env_path("OGRE_TEST_EXE_GPU", ROOT / "build-dist" / ("ogrebattle64" + EXE_SUFFIX))
    return _env_path("OGRE_TEST_EXE", ROOT / "build-null" / ("ogrebattle64" + EXE_SUFFIX))


def runs_root() -> Path:
    return _env_path("OGRE_TEST_RUNS", ROOT / "debug" / "out" / "test-runs")


def resolve_save(spec: str | None) -> Path | None:
    """A save given as a path, or as a file name inside `OGRE_TEST_SAVES`."""
    if not spec:
        return None
    p = Path(spec)
    if p.is_absolute():
        return p
    if (Path.cwd() / p).exists():
        return (Path.cwd() / p).resolve()
    if (ROOT / p).exists():
        return ROOT / p
    return saves_dir() / p


def utc_stamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def utc_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id(label: str = "") -> str:
    tail = secrets.token_hex(2)
    return f"{utc_stamp()}-{tail}" + (f"-{label}" if label else "")


def new_run_root(label: str = "", root: Path | None = None) -> Path:
    """Create `debug/out/test-runs/<run-id>/` and return it."""
    base = root if root is not None else runs_root()
    d = base / new_run_id(label)
    d.mkdir(parents=True, exist_ok=False)
    return d


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fnv1a64_file(path: Path) -> str:
    h = 0xCBF29CE484222325
    data = Path(path).read_bytes()
    for b in data:
        h ^= b
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return "%016X" % h


@functools.lru_cache(maxsize=1)
def git_commit() -> str:
    """Short commit of the checkout, with `+dirty` when the tree has changes."""
    try:
        sha = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        if not sha:
            return "unknown"
        dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        return sha + ("+dirty" if dirty else "")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def rel(path: Path) -> str:
    """A path relative to the repository when it is inside it, for reports."""
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def python_cmd() -> str:
    """The command a report prints for re-running the tool locally."""
    return "python" if os.name == "nt" else "python3"


def tool_cmd(*args: str) -> str:
    quoted = [a if (a and " " not in a) else '"%s"' % a for a in args]
    return " ".join([python_cmd(), "tools/ogretest.py", *quoted])


def interpreter() -> str:
    return sys.executable or python_cmd()
