"""Audio checks for replay tests: capture with OGRE_AUDIO_CAPTURE, judge with tools/audiocheck.py.

Each replay sets `OGRE_AUDIO_CAPTURE=<run>/audio.wav` (the run keeps
`OGRE_NO_AUDIO=1`, AGENTS.md rule 14) and measures the capture after the game
exits. The manifest chooses what is checked:

    audio = "check"            # default: capture and apply the limits below
    audio = "report"           # capture and record the numbers; never fails
    audio = "off"              # no capture
    audio_sound = ["04", "12"] # scenes that must be audible (RMS >= -45 dBFS)
    audio_silence = []         # scenes that must be silent
    audio_device_model = false # OGRE_AUDIO_CAPTURE_DEVICE_MODEL=1 (changes pacing)
    audio_rate_tolerance = 0.0 # |production - 1| limit; 0 is off. Needs the model.
    audio_max_gap_ms = 0       # longest wall gap between buffers; 0 means 500
    audio_max_clicks = 0       # buffer-boundary clicks allowed

Every check also requires no clipping run. `OGRE_TEST_AUDIO=off|report|check`
overrides the mode for every test in a run.

An audio failure turns a passing replay into `fail` with kind `audio`. A replay
that already failed keeps its own result, and the audio numbers go in its
details. The numbers are junit properties (`audio_*`), and the full report is
`<run>/audio.json`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

MODES = ("check", "report", "off")
# A loaded host stretched replays 2-5 times and produced 232-311 ms gaps in both
# audio modes (session 229); a gap above this is reported as an audio failure.
DEFAULT_MAX_GAP_MS = 500
WAV_NAME = "audio.wav"

_audiocheck = None


def audiocheck():
    """tools/audiocheck.py as a module (it is a standalone script)."""
    global _audiocheck
    if _audiocheck is None:
        spec = importlib.util.spec_from_file_location("audiocheck", paths.TOOLS / "audiocheck.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _audiocheck = mod
    return _audiocheck


@dataclass
class AudioSpec:
    mode: str = "check"
    sound: list[str] = field(default_factory=list)
    silence: list[str] = field(default_factory=list)
    device_model: bool = False
    rate_tolerance: float = 0.0
    max_gap_ms: int = 0
    max_clicks: int = 0

    def effective_mode(self) -> str:
        forced = os.environ.get("OGRE_TEST_AUDIO", "").strip().lower()
        return forced if forced in MODES else self.mode


def env(spec: AudioSpec, run_dir: Path) -> dict[str, str]:
    """The variables a run needs for this spec."""
    if spec.effective_mode() == "off":
        return {}
    out = {"OGRE_AUDIO_CAPTURE": str(run_dir / WAV_NAME)}
    if spec.device_model:
        out["OGRE_AUDIO_CAPTURE_DEVICE_MODEL"] = "1"
    return out


def check_args(spec: AudioSpec) -> argparse.Namespace:
    return argparse.Namespace(
        min_seconds=0.0,
        max_clip_runs=0,
        rate_tolerance=spec.rate_tolerance if spec.rate_tolerance > 0 else None,
        max_gap_ms=spec.max_gap_ms or DEFAULT_MAX_GAP_MS,
        max_clicks=spec.max_clicks,
        expect_sound=",".join(spec.sound),
        expect_silence=",".join(spec.silence),
        min_dbfs=-45.0,
    )


def summary_line(rep: dict) -> str:
    parts = [f"audio: {rep['seconds']:.1f} s at {rep['rate']} Hz", f"rms {rep['rms_dbfs']} dBFS"]
    if "production" in rep:
        parts.append(f"production {rep['production']}")
        parts.append(f"max gap {rep['max_gap_ms']} ms")
        parts.append(f"clicks {rep['boundary_clicks']}")
    parts.append(f"clip runs {rep['clip_runs']}")
    parts.append(f"stereo {rep['stereo']}")
    return ", ".join(parts)


def evaluate(spec: AudioSpec, run_dir: Path, res) -> None:
    """Measure `<run>/audio.wav` and fold the result into `res` (a TestResult)."""
    mode = spec.effective_mode()
    if mode == "off":
        return
    wav = run_dir / WAV_NAME
    if not wav.is_file():
        msg = (f"no audio capture at {paths.rel(wav)}: does this executable support "
               "OGRE_AUDIO_CAPTURE, and did the game queue any audio?")
        res.details.append(msg)
        if mode == "check" and res.status == "pass":
            res.status, res.kind, res.message = "fail", "audio", msg
        return
    ac = audiocheck()
    try:
        rep = ac.analyse(wav)
    except (OSError, ValueError, ac.CaptureError) as e:
        res.details.append(f"audio capture unreadable: {e}")
        if mode == "check" and res.status == "pass":
            res.status, res.kind, res.message = "fail", "audio", f"audio capture unreadable: {e}"
        return
    failures = ac.check(rep, check_args(spec))
    rep["failures"] = failures
    rep["mode"] = mode
    (run_dir / "audio.json").write_text(json.dumps(rep, indent=2), encoding="utf-8")
    for key in ("seconds", "rms_dbfs", "production", "max_gap_ms", "boundary_clicks", "clip_runs", "stereo"):
        if key in rep and rep[key] is not None:
            res.properties[f"audio_{key}"] = str(rep[key])
    res.details.append(summary_line(rep))
    for scene, s in rep.get("scenes", {}).items():
        res.details.append(f"audio scene {scene}: {s['seconds']} s, rms {s['rms_dbfs']} dBFS, "
                           f"silence {s['silence']}")
    if failures:
        res.details.extend(f"audio check: {f}" for f in failures)
        if mode == "check" and res.status == "pass":
            res.status, res.kind = "fail", "audio"
            res.message = "audio: " + "; ".join(failures)
