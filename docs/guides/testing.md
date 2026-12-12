# Testing the port: record, replay and the test runner

The port has a test harness. It records the input the game receives together with a
signature of game state. It replays that recording against a fresh boot from a battery
save, and fails on the first state word that differs. `tools/ogretest.py` drives it: it
launches runs, sends console commands, replays tests, writes reports and turns a played
session into a test. The plan is
`Automated test framework plan: Ogre Battle 64 recomp` (2026-12-03); session 220 built
phases L0 to L4 of it. The measurement the design rests on is session 70's
([HANDOFF-2026-09-17-session70.md](../HANDOFF-2026-09-17-session70.md)).

Every run the harness starts sets `OGRE_NO_AUDIO=1` ([AGENTS.md](../../AGENTS.md) rule 14),
`OGRE_MOD_TEST=1`, `OGRE_BG=0`, `OGRE_MOUSE=off`, a fresh `OGRE_PREF_DIR` and a fresh copy
of the save with `OGRE_SAVE_RESET=1`. The source save is hashed before and after every run,
and a run that changed it fails.

## Quick reference

| Command | Does |
|---|---|
| `make test-unit` | The no-ROM unit tests (`python -m unittest discover -s tests/unit`) |
| `make test-smoke` | Boot to the title headless, then replay the tests tagged `smoke` |
| `make test` | Replay every test once; `debug/out/test-runs/<run-id>/junit.xml` and `summary.txt` |
| `make test-replay R=<name>` | One test or recording |
| `make test-determinism R=<name> N=10` | One recording N times, with the first differing key per run |
| `make test-sweep` | Force each scene id with `OGRE_SCENE` and diff against `tests/baselines/sweep.json` |
| `make track-promote S=<session> NAME=<name>` | Turn a tracked session into a test |
| `make null` | Configure and build `build-null` (`-DOGRE_USE_RT64=OFF`); on Windows run it from a VS developer prompt |

Every target is a thin wrapper around `python tools/ogretest.py <command>`; each command
has `--help`. Environment: `OGRE_TEST_ROM` (default `assets/ogre64.z64`),
`OGRE_TEST_SAVES` (default `assets/saves/`), `OGRE_TEST_EXE` (default
`build-null/ogrebattle64.exe`; `--gpu` uses `build-dist/ogrebattle64.exe`). A missing ROM,
save or executable is reported as SKIP.

## The recording

A recording is one JSON Lines file. `app/src/input_record.cpp` writes it from the app's
`get_input` callback for controller 0; that callback merges keyboard, pad, the console
`press`, scripted taps and mouse clicks, so every input source ends at one call. The overlay
path goes through the same call, so the idle pad the game saw while the overlay was open is
what is recorded.

```
{"t":"header","format":1,"sig_version":1,"rom":"BE6ADAA5C3F8F7A9","commit":"...","save":"...","save_fnv64":"...","speed":4,"audio":"none","renderer":"null","env":{...},"mods":[],"replayable":true,"source":"record"}
{"t":"seg","i":0,"sig":{"scene":"0004","step":"0000","next":"0000","cur":"00000000","aux":"00"},"b":"0000","x":0,"y":0,"polls":412}
{"t":"mark","n":1,"note":"...","seg":13,"polls_in_seg":836,"sig":{...},"probe":{"mission_cursor":"...","army":"..."},"shot":""}
{"t":"dl","seg":2,"polls_after":30,"ucode":"CF55FAE288BFE48D","hash":"7D210D6667FFF1F8"}
{"t":"taint","reason":"w"}
{"t":"end","reason":"quit","code":0,"segments":14}
```

- A segment is one input (`b` the button word, `x`/`y` the stick floats `get_input` returned)
  held for `polls` input polls under one signature. A new segment starts when the input or
  the signature changes.
- The game thread only queues lines; the main thread writes and flushes them, so a crash
  leaves a valid file up to the last drained line.
- `taint` lines mark a recording that a console `w`, a checkpoint `load`, a forced
  `OGRE_SCENE`, a mid-run speed change or a mid-run `track on` touched. `promote` refuses a
  tainted or `replayable:false` recording without `--force`.

### Signature (sig_version 1)

| Key | Source |
|---|---|
| `scene` | half `0x800E810E` (`g_active_scene_id`) |
| `step`, `next` | halves `0x8018F1C0`, `0x8018F1C2` (the New Game script words) |
| `cur` | scene `0x05`: the map cursor, s16 `state+0x52` (x) and `state+0x54` (y), `state = *(0x80197B18)`; otherwise `00000000` |
| `aux` | scene `0x05`: byte `state+0x50` (cursor draw flag); otherwise `00` |

Excluded on purpose:

- `g_pending_scene` (`0x800C4C26`). The dispatcher stores `0xFFFF` before every enter, so
  its `0x8000|id` value lives for one retrace and a run samples it for 0, 1 or 2 polls.
- The map state header's allocator pointers, `state[+0x108]` (a free-running animation
  tick, session 70), framebuffers, thread structs, audio and every absolute counter.
- Scene `0x03`. The words at `0x800E91D0` alternate every poll during the mission intro
  (`00A00078`/`02` and `00010001`/`42`), so that address holds different data at different
  moments. Missions have no anchor words until the developer names them (AGENTS.md rule 1).
  The mission cursor object is compared as a probe at bookmarks only.

### Probes

A bookmark records FNV-1a 32 hashes of named regions (`kProbes` in `input_record.cpp`):
`mission_cursor` (`0x800E91D0`, `0x1C` bytes) and `army` (`0x80196A78`, `0x94` bytes: the
army name at `+0x00` and the gold at `+0x14`; [notes-save-items.md](../notes-save-items.md)). Replay compares them at the same position.

## Replay rule

`OGRE_INPUT_REPLAY=<file>` replaces controller 0's input with the recording's. Polls are
counted from the moment a signature is entered, so the variable boot offset session 70
measured never enters the count.

1. **Counted** (the next segment has the same signature: an input change inside one
   state): advance after exactly the recorded poll count.
2. **Waiting** (the next segment has another signature): hold the input until the live
   signature equals the next one. An early arrival is accepted. If the live signature equals
   a segment 2 to 8 ahead and every segment in between has the same input (transient states
   this run did not show), skip to it.
3. A counted segment whose live signature changes is `kind=sig`. A wait longer than the
   segment's polls plus `OGRE_REPLAY_WAIT_POLLS` (default 1800) is `kind=timeout`. A probe
   difference at a bookmark is `kind=probe`.
4. A bookmark is checked once: on the poll that applies its position, or when the player
   leaves its segment.

The replay path reads no clock. `tests/unit/test_clock_free.py` fails if
`app/src/input_record.cpp` contains `SDL_GetTicks`, `std::chrono`, `time(`, `clock(`,
`GetTickCount` or `QueryPerformance`. Wall-time work (session folder names) is in
`app/src/track_session.cpp`.

Output lines: `[replay] start`, `[replay] progress seg=i/N`, `[replay] mark n= seg=`,
`[replay] dl seg= match|differ|skipped`, `[replay] ok segments=N polls=P`, and
`[replay] MISMATCH seg=i kind=sig|timeout|probe|dl key=<k> expected=<v> live=<v> held=<h> polls=<p>`.
`OGRE_REPLAY_EXIT=1` exits 0 on ok, 3 on a mismatch and 4 when the recording cannot be read.

`tools/ogretest/replay_model.py` is a Python model of the same rule. The unit tests drive it
with a fake poll source; it must stay identical to the C++ player.

## Display-list hash (headless build)

`app/src/null_renderer.cpp` hashes each graphics task's display list, keyed by the XXH3-64 of
the task's ucode text (the RT64 database method; see [emulator-first.md](emulator-first.md)
§3). The walk interprets only commands that F3DEX2 and S2DEX2 encode the same way: 8-byte
commands, `G_DL` (`0xDE`), `G_ENDDL` (`0xDF`) and the segment `G_MOVEWORD`. It hashes both
words of every executed command, pointer words included: the port's heap repeats, so raw
words are stable across runs. `OGRE_DL_HASH=deref` hashes the bytes behind each pointer
instead; it was measured less stable and is kept for measurement only.

A recording made on the headless build stores the hash 30 polls after each signature is
entered. The gfx thread hashes a task after the game submits it, so a hash taken at exactly
poll 30 matched 21 of 30 title replays; the player accepts the recorded hash anywhere in the
±8 polls around that point. A difference is reported and does not fail the replay unless
the manifest sets `dl = "strict"` (`OGRE_REPLAY_DL=strict`). A hash proves the game
submitted the same drawing; it says nothing about how a renderer drew it.

## Audio checks

Every replay records the game's audio (`OGRE_AUDIO_CAPTURE=<run>/audio.wav`; the run keeps
`OGRE_NO_AUDIO=1`) and measures it with `tools/audiocheck.py` after the game exits
(`tools/ogretest/audio.py`). The numbers go in the test's details, as junit properties
(`audio_seconds`, `audio_rms_dbfs`, `audio_production`, `audio_max_gap_ms`,
`audio_boundary_clicks`, `audio_clip_runs`, `audio_stereo`) and in `<run>/audio.json`.

The manifest chooses the checks:

| key | default | meaning |
|---|---|---|
| `audio` | `"check"` | `check` fails a passing replay on an audio failure; `report` records only; `off` does not capture |
| `audio_sound` | `[]` | scene ids (hex strings) whose RMS must be at least -45 dBFS |
| `audio_silence` | `[]` | scene ids that must be below -45 dBFS |
| `audio_device_model` | `false` | `OGRE_AUDIO_CAPTURE_DEVICE_MODEL=1`: pace the deviceless run like an output device. It changes the game's pacing, so a recording made without it may replay differently |
| `audio_rate_tolerance` | `0` (off) | the limit on \|production - 1\|; needs `audio_device_model` |
| `audio_max_gap_ms` | `0` (500) | the longest wall-clock gap between two AI buffers. Replays slowed 2-5 times by a loaded host reached 311 ms |
| `audio_max_clicks` | `0` | buffer-boundary discontinuities allowed |

`check` always requires a capture and no clipping run. `OGRE_TEST_AUDIO=off|report|check`
overrides the mode for every test in one run. The smoke check `boot-title` requires audible
audio in scene `0x04`.

A replay that already failed keeps its own result; the audio lines are added to its details.
A passing replay that fails an audio check becomes `fail` with kind `audio`.

Production is audio seconds over wall seconds. Without the device model a deviceless run
produces about 1.035 times the speed (the AI never reads busy), so the replays at
`OGRE_SPEED=4` read about 4.1; the number is reported and not checked.

On upstream's runtime, where the audio task runs on the SP task thread,
`title-to-load-game`, `title-load-game-loop` and `load-game-to-map-cursor` fail with 2-4
buffer-boundary discontinuities each. An A/B with PR #3's runtime gave 0 discontinuities in 9
inline replays and 104 in 7 of 9 replays with `OGRE_AUDIO_INLINE=0`
(`docs/HANDOFF-2026-12-12-session229.md`). These three tests pass the audio checks once the
audio task runs inline.

## Driving a run from an agent

AGENTS.md rules 9 and 11 allow an agent to use the harness, and drive the game through it,
only when a save has been prepared for the run. Harness input is keyed on game state, never
on a wall-clock schedule.

```sh
run=$(python tools/ogretest.py launch --save suspend-mission1.sav --speed 4)
python tools/ogretest.py ctl --run "$run" wait --scene 0x04 --timeout 60
python tools/ogretest.py ctl --run "$run" press start 8
python tools/ogretest.py ctl --run "$run" state
python tools/ogretest.py ctl --run "$run" bookmark "reached load game"
python tools/ogretest.py ctl --run "$run" quit 0
python tools/ogretest.py promote "$run" --name my-test --until bookmark:1
```

`ctl` writes the command and an `echo <id>` line to the console file atomically and reads
`run.log` until `[console] echo <id>`. Poll counts are decimal in the tool (the console
takes hex). It never sends `w` or `load`. The game keeps running while the agent thinks, so
drive only screens that wait for input (menus, dialogue, the world map).

Console commands added for the harness: `echo <id>`, `quit [code]` (exits with that code
after flushing the recording; `OGRE_EXIT_AFTER_MS` still exits 0), `bookmark [note]`,
`shot [name]` (GPU build only; PPM files under the run's `shots/`), `track on|off`. The `c`
line is `scene= root= pending= desc= mask= step= next= spin=`; `root` is
`g_root_scene_id` (`0x800E8214`) and `pending` is `g_pending_scene` (`0x800C4C26`).

### Route from `suspend-mission1.sav`

The save is a first-mission suspend save. The Load Game screen (`0x12`) lists only
SUSPEND DATA (Magnus, Prologue Scene 1, Tenne Plains). The first A opens "Data will be
erased when game is resumed. Proceed?" with the cursor on Yes; a second A resumes into the
mission (`0x03`, Theodricus Mine) with a "Winning condition" note that waits for input. On
this machine the first A takes effect only about 5 s after the Load Game screen appears.
The game erases the suspend record when it loads it, so each run loads a fresh copy and
the source file is never written.

### Test saves

Tests name a save in `OGRE_TEST_SAVES` (default `assets/saves/`, gitignored); no save is
committed.

| Save | What it holds | Made by | Used by |
|---|---|---|---|
| `suspend-mission1.sav` | SUSPEND DATA only: Magnus, Prologue Scene 1, Tenne Plains, 0:39:45; resumes into the mission (`0x03`) | the developer | five tests |
| `world-map-sombra1.sav` | GAME DATA 1: Magnus, Prologue, Alba, 0:18:23; loads onto the world map (`0x05`, Sombra 1) | session 220: New Game from a blank battery, A through the opening (map at the 62nd press at speed 4), then the map's `R` menu → Save → slot 1 → Yes; sha256 `4107adad…` | `load-game-to-map-cursor` |

The Load Game book showing the slot's text is the evidence that a save loads (decision
2026-09-18 (78)); reaching scene `0x05` alone is not, because a blank battery also gets
there. The docs name further saves on the developer's other machine (`prologue.n64`,
`save-mission-1.srm`, `escort_suspend.bin`, `scene_5_suspend.bin`,
`suspend_final_boss.n64`); copying them into `assets/saves/` widens what can be tested.
GameFAQs hosts five N64 saves for the game (36 KB each, the DexDrive `.N64` size that
`OGRE_SAVE` and `tools/sramsave.py` import), but it refuses automated downloads.

The world map's `R` menu needs a release between presses: `ctl press right 6` sent twice
in a row moved the cursor once. Send `press none 10` between direction presses.

## Playthrough tracking

`settings.cfg` `track = on`, or `OGRE_TRACK=1` / `OGRE_TRACK=<dir>`, records every launch
from the first poll into `<config>/sessions/<UTC>-<id>/`:

```
session.json      header and summary
start/            start.sav (the battery before the game read it), settings.cfg, controls.cfg, mods.json
recording.jsonl   header, segments, bookmarks
shots/            PPM files (GPU build)
end.sav           battery at exit
error.log         after a crash, with crash-rdram.bin
```

While tracking, key `1` drops a bookmark (with a screenshot) and key `2` takes a screenshot.
Tracking turns on these two keys only; it does not turn on the watched command file. A
session started with `track on` mid-run is `replayable:false`. Record with the mouse setting
off: `map_cursor.cpp` and `mission_cursor.cpp` write the cursor into guest RAM outside
`get_input`, so a mouse-driven recording does not replay.

`promote <session> --name N --until bookmark:K` copies the recording trimmed at bookmark K
into `tests/recordings/N/`, writes `tests/manifests/N.toml`, replays it three times and
refuses it unless all three match. `--xfail` keeps a test that reproduces a known bug; it
needs the same mismatch (kind, segment and key) in all three runs, and the suite fails when
the bug stops reproducing. `--save-ref NAME` names a save in `OGRE_TEST_SAVES` instead of
copying it into the repo.

## Scene sweep

`sweep` forces each scene id with `OGRE_SCENE` on the headless build, judges the run with
`tools/runlog.py --check`, and compares the verdicts with `tests/baselines/sweep.json`. A
forced scene enters without the pre-state a natural path builds (AGENTS.md rule 9), so the
sweep is read as a diff against its baseline. The baseline at session 220: 20 scenes pass,
and `0x02`, `0x03`, `0x0D` and `0x0E` end in an access violation (`0xC0000005`) when forced.

## Measured results

Session 220, Windows 11, headless build, `suspend-mission1.sav` (the developer's
first-mission suspend save). Each replay checks every segment signature, the probes at its
bookmark, and the source save's sha256 before and after the run.

**Save repeatability gate.** The plan requires all four checks to pass.

| Check | Run | Result |
|---|---|---|
| 1. The save file is never changed | sha256 before and after every run | identical in every run (`d8c7256b…`) |
| 2. Loading the save is repeatable | `load-suspend-to-mission` (boot, title, Load Game, resume into the mission), 20 replays at speed 4 | 20/20 `[replay] ok`, probes match at the mission bookmark |
| 3. A short replay is repeatable | the same recording (~98 s of game time): 20 at speed 4, 10 at speed 2, 5 with `OGRE_TRACE_HOOKS=1` | 34/35. The 35th (trace hooks, run 5) ended in an access violation on the title, before any signature differed |
| 4. Replay input is data, never a timer | `tests/unit/test_clock_free.py` | passes |

**The gate is not passed: check 3 is 34 of 35.** Every finished replay matched. The failure
is a crash in the game's audio path, `func_80087A90` (libaudio reverb `_loadOutputBuffer`)
reading `d->rs->delta` through a corrupted pointer, right after the audio microcode bailed
(`Unhandled jump target 0x0000`). The cause found so far is in the port: the runtime's
bring-up dummy response on the audio completion queue `0x800C49E8` releases the audio thread
before its RSP task finishes, so the thread rewrites the one command list (`0x80136110`)
while the microcode still reads it. That race was measured with no recorder or player
running. The audio bailout appeared in 2 of 164 harness runs and 0 of 40 trace-hooks boots
without the harness. See the session 220 handoff.

Poll counts that varied between replays were all in waiting segments (boot scenes
`0x09`/`0x0A`, the title and Load Game, by 1 to 7 polls). Counted segments matched exactly.

**Other exit checks.**

| Phase | Check | Result |
|---|---|---|
| L0 | From the suspend save, a script reaches the mission with `press` and `wait`, reads army gold and quits with code 0 | 5/5: `launch --replay` of `load-suspend-to-mission`, `ctl wait --scene 0x03`, `ctl read 0x80196A8C` = `0x000003E8` (1000 gold), `ctl quit 0` exits 0 |
| L1 | A recording with one edited button fails and names the first word that differs | `MISMATCH seg=4 kind=sig key=scene expected=0004 live=0012`, exit 3 |
| L1 | A route longer than a minute with five scene changes | `title-load-game-loop`: 8 scene changes, ~101 s of game time, 10/10 |
| L2 | A session recorded with sound replays without it | `sound-on-title-loop`, recorded with the device open (`sounds = on`, `volume = 0`), 3/3 at promote and 1/1 in `make test` with `OGRE_NO_AUDIO=1` |
| L2 | Tracking writes a session folder; `start.sav`/`end.sav` match the battery; no file with tracking off | passed (C++ thread checks); key presses on `1`/`2` were not pressed by a person |
| L3 | `make test` replays five recordings and writes a report | 6/6, 2 min 20 s, `junit.xml` and `summary.txt` (seven tests after `load-game-to-map-cursor` was added) |
| L3 | A build with one seeded fault fails, and the summary names the segment | a probe that drops A: 2 tests fail with `seg=12 kind=timeout key=scene expected=0003 live=0012`; reverted and proven |
| L3 | `test-unit` passes on a hosted runner | 147 tests pass locally; the workflow has not run on GitHub yet |
| L4 | The display-list hash passes ten of ten on the title and the map | title 10/10 (30/30), Load Game 10/10; map (`load-game-to-map-cursor`, 10 replays): 88 of 90 hashes match, segments 17, 30 and 35 match 10/10, segments 12 and 23 match 9/10 |
| L4 | A coverage number is stored per build | `tests/baselines/coverage-trend.jsonl`: 9.05% (449/4963) |

The seeded fault left `resume-dialog-no` passing: dialog state is not a signature word, so a
test whose only effect is inside a dialog asserts the scene and nothing else.

The display-list check differs in about one replay in four at the mission segment (scene
`0x03`, 15 of 20 match) and on some title-loop segments. The other segments match every time.

**Dump byte order.** Measured on the army name "Blue Knights" at `0x80196A78`:
`OGRE_RAM_KEY` full images store ROM order (`42 6C 75 65`); the console `dump`, `snap` and the
`OGRE_DUMP_RDRAM` exit dump store host order (`65 75 6C 42`). `tools/rdram.py` detects the
order from `jr $ra` in the code region and reads both. `OGRE_RDRAM_ORDER=rom|host` overrides
it. `tests/unit/test_rdram_order.py` holds the fixtures.

## Limits

- Missions and battles are not anchored. `rand` (`func_8009C7CC`) is seeded from
  `osGetTime` at boot (see [runtime.md](../reference/runtime.md) "Random numbers and the
  guest clock"), so code that calls it is not expected to repeat across runs.
- The browser build has its own `get_input` and no recorder.
- Mouse-driven cursor writes are not recorded.
- Screenshots exist only on the GPU build; the headless build has the display-list hash.
- Only `junit.xml` and `summary.txt` may leave the machine: screenshots and memory dumps hold
  copyrighted game output.
