"""Test manifests: `tests/manifests/<name>.toml`.

One manifest names one replay test:

    name = "load-game-to-map"
    recording = "tests/recordings/load-game-to-map/recording.jsonl"
    save = "tests/recordings/load-game-to-map/start.sav"
    sets = ["smoke"]
    xfail = false
    renderer = "null"
    wait_polls = 1800
    hang_s = 0          # 0: derived from the recording
    timeout_s = 0       # 0: derived from the recording
    note = "Load Game from the suspend save, to the world map"
    source = "<session folder name, or its path inside the repository>"
    until = "bookmark:2"
    promoted_utc = "2026-12-04T10:00:00Z"
    promoted_commit = "1f85c81"
    expect = ""         # for an xfail test: the mismatch seen at promote time
    dl = "strict"       # optional: a display-list difference fails the replay

Paths are relative to the repository root. `save` may instead be
`save_name = "suspend-mission1.sav"`, which is looked up in `OGRE_TEST_SAVES`,
for a save that is kept out of git.

Every test is in the `all` set. `smoke` is opt-in. `nightly` runs every test.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import paths

SETS = ("smoke", "nightly", "all")


class ManifestError(ValueError):
    pass


@dataclass
class Manifest:
    name: str
    recording: str
    save: str = ""
    save_name: str = ""
    sets: list[str] = field(default_factory=list)
    xfail: bool = False
    renderer: str = "null"
    wait_polls: int = 0
    hang_s: float = 0.0
    timeout_s: float = 0.0
    note: str = ""
    source: str = ""
    until: str = ""
    promoted_utc: str = ""
    promoted_commit: str = ""
    expect: str = ""
    dl: str = ""                 # "strict": a display-list difference fails the replay
    path: Path | None = None

    def recording_path(self) -> Path:
        return paths.ROOT / self.recording

    def save_path(self) -> Path | None:
        if self.save:
            return paths.ROOT / self.save
        if self.save_name:
            return paths.saves_dir() / self.save_name
        return None

    def in_set(self, name: str) -> bool:
        if name in ("all", "nightly"):
            return True
        return name in self.sets


ORDER = ("name", "recording", "save", "save_name", "sets", "xfail", "renderer", "wait_polls",
         "hang_s", "timeout_s", "dl", "note", "source", "until", "promoted_utc", "promoted_commit", "expect")


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v) if v != int(v) else "%d.0" % int(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    s = str(v)
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return '"%s"' % s


def dumps(m: Manifest) -> str:
    lines = [f"# ogretest manifest: replay test `{m.name}` (tools/ogretest.py replay {m.name})"]
    for key in ORDER:
        v = getattr(m, key)
        if key in ("save", "save_name", "dl") and not v:
            continue
        lines.append(f"{key} = {_toml_value(v)}")
    return "\n".join(lines) + "\n"


def loads(text: str, path: Path | None = None) -> Manifest:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ManifestError(f"{path or '<manifest>'}: {e}") from None
    where = str(path or "<manifest>")
    for key in ("name", "recording"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ManifestError(f"{where}: '{key}' is required")
    unknown = sorted(set(data) - set(ORDER))
    if unknown:
        raise ManifestError(f"{where}: unknown key(s) {', '.join(unknown)}")
    sets = data.get("sets", [])
    if not isinstance(sets, list) or not all(isinstance(s, str) for s in sets):
        raise ManifestError(f"{where}: 'sets' must be a list of strings")
    bad = [s for s in sets if s not in SETS]
    if bad:
        raise ManifestError(f"{where}: unknown set(s) {', '.join(bad)} (known: {', '.join(SETS)})")
    kwargs = {k: data[k] for k in ORDER if k in data}
    m = Manifest(**kwargs)
    m.path = path
    if m.renderer not in ("null", "rt64"):
        raise ManifestError(f"{where}: renderer must be \"null\" or \"rt64\"")
    if m.dl not in ("", "strict"):
        raise ManifestError(f"{where}: dl must be \"strict\" or absent")
    return m


def load(path: Path) -> Manifest:
    return loads(Path(path).read_text(encoding="utf-8"), path=Path(path))


def load_all(directory: Path | None = None) -> list[Manifest]:
    d = directory or paths.MANIFESTS
    if not d.is_dir():
        return []
    return [load(p) for p in sorted(d.glob("*.toml"))]


def find(name_or_path: str) -> Manifest | None:
    p = Path(name_or_path)
    if p.suffix == ".toml" and p.is_file():
        return load(p)
    cand = paths.MANIFESTS / f"{name_or_path}.toml"
    if cand.is_file():
        return load(cand)
    return None
