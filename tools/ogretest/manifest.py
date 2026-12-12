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
    audio = "check"     # optional: check (default), report or off; see audio.py
    audio_sound = ["04"]  # optional audio expectations, see tools/ogretest/audio.py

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

from . import audio as audio_mod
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
    audio: str = "check"         # check / report / off (tools/ogretest/audio.py)
    audio_sound: list[str] = field(default_factory=list)
    audio_silence: list[str] = field(default_factory=list)
    audio_device_model: bool = False
    audio_rate_tolerance: float = 0.0
    audio_max_gap_ms: int = 0
    audio_max_clicks: int = 0
    path: Path | None = None

    def audio_spec(self) -> audio_mod.AudioSpec:
        return audio_mod.AudioSpec(mode=self.audio, sound=list(self.audio_sound),
                                   silence=list(self.audio_silence),
                                   device_model=self.audio_device_model,
                                   rate_tolerance=float(self.audio_rate_tolerance),
                                   max_gap_ms=self.audio_max_gap_ms, max_clicks=self.audio_max_clicks)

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
         "hang_s", "timeout_s", "dl", "audio", "audio_sound", "audio_silence", "audio_device_model",
         "audio_rate_tolerance", "audio_max_gap_ms", "audio_max_clicks",
         "note", "source", "until", "promoted_utc", "promoted_commit", "expect")

# Written by dumps() only when they differ from these defaults.
OPTIONAL_DEFAULTS = {"save": "", "save_name": "", "dl": "", "audio": "check", "audio_sound": [],
                     "audio_silence": [], "audio_device_model": False, "audio_rate_tolerance": 0.0,
                     "audio_max_gap_ms": 0, "audio_max_clicks": 0}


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
        if key in OPTIONAL_DEFAULTS and v == OPTIONAL_DEFAULTS[key]:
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
    if m.audio not in audio_mod.MODES:
        raise ManifestError(f"{where}: audio must be one of {', '.join(audio_mod.MODES)}")
    for key in ("audio_sound", "audio_silence"):
        v = getattr(m, key)
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ManifestError(f"{where}: '{key}' must be a list of scene ids as strings")
    if not isinstance(m.audio_device_model, bool):
        raise ManifestError(f"{where}: audio_device_model must be true or false")
    if not isinstance(m.audio_rate_tolerance, (int, float)) or m.audio_rate_tolerance < 0:
        raise ManifestError(f"{where}: audio_rate_tolerance must be a number >= 0")
    if m.audio_rate_tolerance > 0 and not m.audio_device_model:
        raise ManifestError(f"{where}: audio_rate_tolerance needs audio_device_model = true "
                            "(a deviceless run produces about 3.5% more audio than real time)")
    for key in ("audio_max_gap_ms", "audio_max_clicks"):
        v = getattr(m, key)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ManifestError(f"{where}: '{key}' must be an integer >= 0")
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
