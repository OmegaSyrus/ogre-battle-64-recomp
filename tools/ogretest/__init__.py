"""ogretest: record/replay test framework for the Ogre Battle 64 recompilation.

The package is the Python half of the framework described in the test plan
(`docs/guides/testing.md` once written). `tools/ogretest.py` is the command-line
entry; each module has one job:

- `paths`        repository paths, environment defaults, run-folder creation.
- `recording`    the JSON Lines recording format: parse, write, trim, compare.
- `replay_model` a pure-Python model of the replay rule the C++ player follows.
- `launcher`     starts the game with a fresh settings folder and a run folder.
- `console`      the `ctl` client over the watched console file.
- `shots`        PPM -> PNG conversion for presented-frame captures.
- `manifest`     the `tests/manifests/<name>.toml` format.
- `report`       `junit.xml` and `summary.txt`.
- `runner`       `replay`, `determinism` and `run`.
- `promote`      turn a tracked session into a test.
- `sweep`        the forced-scene boot sweep and its baseline.
- `cover`        the coverage trend.
- `cli`          argument parsing.

Nothing here imports a third-party package; Python 3.11 or newer is required
(`tomllib`).
"""

__all__ = ["__version__"]
__version__ = "1"
