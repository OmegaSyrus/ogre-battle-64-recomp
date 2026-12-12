#!/usr/bin/env python3
"""ogretest: record/replay tests, the console client and the scene sweep.

The code is the `tools/ogretest/` package; this file is its entry point.
Run `python tools/ogretest.py --help`, or `--help` after any subcommand.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ogretest.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
