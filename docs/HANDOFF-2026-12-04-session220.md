# Session 220 handoff — the test harness: record, replay, runner and CI

> **Summary.** Session 220 handoff — **the test harness: record, replay, runner and CI.** Session 220 built phases L0 to L4 of the automated test framework plan (2026-12-03). The game records controller 0's input with a state signature (`app/src/input_record.cpp`) and replays it anchored on that signature. `tools/ogretest.py` launches and drives runs, replays tests, promotes sessions and writes JUnit reports. Six tests replay 6/6 with `make test`. The save repeatability gate scored 20/20, 34/35 and 1 pass: check 3 lost one run to a crash in the port's audio path, which this session traced to a race between the runtime's dummy audio reply and the audio microcode. The gate is therefore not passed, and the audio fix is the next step.

## Goal

Build the plan's core (L0 to L4) on this Windows machine and test it: the console client, the
recorder and player, playthrough tracking, the runner and CI, and the headless checks. Run the
save repeatability gate.

## Result

| Phase | Delivered | Exit check |
|---|---|---|
| L0 | `ogretest launch`/`ctl` over the console file with `echo` and `quit <code>`; the scene sweep and its baseline; the dump byte-order fixtures; the time-function search; `make null` | 5/5 runs reach the mission from the suspend save, read the gold word (`0x000003E8`) and quit 0 |
| L1 | `input_record.{hpp,cpp}`, the hook in `get_input`, `OGRE_INPUT_RECORD`/`OGRE_INPUT_REPLAY`, signature v1, `ogretest determinism` | edited button: `MISMATCH seg=4 kind=sig key=scene`, exit 3; long route `title-load-game-loop` (8 scene changes, ~101 s) 10/10; the gate: see below |
| L2 | tracking (`track = on`, `OGRE_TRACK`), session folder, keys 1/2, the capture path, crash finalisation, `promote` | session folders verified; a session recorded with the audio device open replays 3/3 and 1/1 with audio off |
| L3 | the runner with fresh pref dirs, timeouts, hang detection, job-object cleanup, JUnit and summary, make targets, `.github/workflows/test-unit.yml` | `make test` 6/6 in ~2.5 min; a seeded fault (A dropped) fails 2 tests with `seg=12 kind=timeout key=scene expected=0003 live=0012` |
| L4 | the display-list hash in `null_renderer.cpp`, the sweep and coverage in nightly, `tests/baselines/coverage-trend.jsonl` | title 10/10 (30/30), Load Game 10/10, the map not reachable from this save; coverage 9.05% stored |

`docs/guides/testing.md` is the user guide and holds every measurement.

### The save repeatability gate

| Check | Result |
|---|---|
| 1. The save is never changed | sha256 identical before and after every run |
| 2. Loading the save is repeatable (20 runs) | 20/20 |
| 3. A short replay is repeatable (20 at speed 4, 10 at speed 2, 5 with `OGRE_TRACE_HOOKS=1`) | 34/35 |
| 4. No clock read in the replay path | `tests/unit/test_clock_free.py` passes |

The failed run is `debug/out/test-runs/20261204T080850Z-f977-determinism-load-suspend-to-mission/load-suspend-to-mission-r05/`.
It ended in `0xC0000005` on the title (segment 3, the player holding an idle pad) before any
signature differed. The plan forbids re-running a check until it passes, and no re-run was made.

## The crash: the audio thread runs one task ahead

Evidence (a debug-info build in the scratchpad, not in the repo):

- The fault is `build-null/ogrebattle64.exe+0xA3124`, `addss (%rsi,%r8),%xmm0`, which
  llvm-symbolizer maps to `func_80087A90` (`RecompiledFuncs/funcs_4.c:4794`). The guest
  instruction is `0x80087B50 lwc1 $f0, 0x20($v0)` after `0x80087B4C lw $v0, 0x24($s3)`.
  `func_80087A90` matches libaudio reverb `_loadOutputBuffer(ALFx*, ALDelay* d, ...)`; the read
  is `d->rs->delta` with `d->rs = 0xFF05FF6E`, which is two s16 samples (-251, -146).
- In a title RDRAM image the reverb `ALDelay` array ends at `0x8012DE6F` and the delay line
  starts at `0x8012DE70`, so `delay[3].rs` (`0x8012DE6C`) is the word just before the sample
  buffer.
- The previous stderr line is `Unhandled jump target 0x0000 in microcode audio_ucode` and the
  `audio_ucode_guard` bail (`app/src/rsp.cpp`). A target of `0x0000` is a dispatch slot that
  still holds 0, so a command selected slot 7 or 8 before any `SETLOOP`. Session 75's case was a
  nonzero half-address (`0x1226`).
- `func_80080F78` fills the audio task at `0x800C4B50`, sends it, and waits on `0x800C49E8`.
  Every audio task uses the same command list, `data_ptr` `0x80136110`.
- The runtime posts msg 0 to a watched queue whenever a thread blocks on it while it is empty
  (`tools/N64ModernRuntime/ultramodern/src/mesgqueue.cpp:684-696`). For `0x800C49E8` that
  releases the audio thread before its task finishes. Counted with a probe (`probe220`, in a
  scratchpad copy only): early wakes on ~99% of tasks; lists rewritten while the microcode
  still read them: 0 of 4000 at normal load, 0-4 of 8000 with trace hooks, 98 and 183 of 8000
  with trace hooks while a build loaded the machine.
- A second early-wake source: `sp_complete` posts the same `OS_EVENT_SP` message for gfx and
  audio tasks (`events.cpp:341-345`, called at `:451` for gfx and `:377` for audio), and
  `osSpGetStatus` always reports halted (`sp.cpp:56-58`). With the dummy removed, 872 of 4000
  wakes were still early. Running the audio task on the submitting thread gave 0 of 8000.
- The race was measured with no recorder or player. The audio bail appeared in 2 of 164 harness
  runs today (one crashed, one recovered) and in 0 of 40 trace-hooks boots without the harness.

Not proven: that a list rewritten mid-task produced this bail, and that the bailed task wrote
the PCM over `delay[3].rs`. The cheapest discriminating experiment (Grok 4.7 review): copy
`data_ptr`/`data_size` at `run_task` entry and `memcmp` when the task bails; an unchanged list
kills the tear as the cause.

Candidate fix, not applied: run `M_AUDTASK` synchronously inside `submit_rsp_task` in the
native build, as the browser build already does under `__EMSCRIPTEN__` in
`patches/n64modernruntime-ob64.patch` (session 205), keep `sp_complete`, keep the
`rsp_task_mutex` around `run_task` (audio and njpeg share `dmem[]`), and delete the dummy
reply for `0x800C49E8`. Keep `audio_ucode_guard`. This corrects session 75 §6's reading of the
trigger.

## Other findings

- **The RNG is seeded from the clock.** `rand` is `func_8009C7CC` over `0x800C47D0`; `srand` is
  `func_8009C7C0`; the boot path `func_80071EB0` → `func_800764E0` seeds it from `osGetTime`
  (`0x800765A4`, `0x800765AC`). `docs/reference/runtime.md` "Random numbers and the guest clock".
- **The scene `0x03` cursor words alternate.** `0x800E91D0` reads `00A00078`/`02` and
  `00010001`/`42` on alternating polls of the mission intro, so it is not a signature word.
- **`g_pending_scene` is a one-retrace handshake** and is not a signature word.
- **Dump byte order.** `OGRE_RAM_KEY` full images are ROM order; the console `dump`, `snap` and
  the `OGRE_DUMP_RDRAM` exit dump are host order. `tools/rdram.py` read the host-order images
  byte-reversed; it now detects the order (`jr $ra` in the code region).
- **The console `rb` printed wrong bytes for counts above 1** (a contiguous run from
  `addr ^ 3`); it now reads each logical byte. The `c` line gains `root=` (`0x800E8214`) and
  `pending=` is now `g_pending_scene`.
- **On Windows the exe dropped redirected output.** `main.cpp` reopened stdout/stderr on
  `CONOUT$` after `AttachConsole`; it now keeps a handle that is a file or a pipe.
- **The suspend save's route.** The Load Game screen lists only SUSPEND DATA; the first A opens
  "Data will be erased when game is resumed. Proceed?" and a second A resumes into the mission
  (`0x03`, Theodricus Mine). The first A takes effect ~5 s after the screen appears.
- **The sweep reads a stalled boot as "unreached".** One sweep run during heavy machine load
  ran no recompiled function in 12 s for scene `0x09`; the scene passed 3/3 alone.
- **`resume-dialog-no` survives a fault that drops A**, because dialog state is not a
  signature word.

## How it was built and checked

Opus threads did the work in parallel, each owning separate files: the C++ thread (recorder,
console, tracking, capture path; two rounds), the Python thread (`ogretest`, unit tests, make
targets, workflow; two rounds), the L4 thread (display-list hash), and a crash thread
(symbolising the audio crash). Grok 4.7 (cursor-agent) reviewed the interface spec (medium),
the C++ code (high), the Python code (medium) and the audio-race diagnosis (high). Every
review item was checked against the code before it was acted on.

Verification run in this session:

- `make test-unit`: 149 tests pass.
- `make test`: 6/6. `make test-smoke`: 3/3 (`boot-title` plus two tests).
- `ogretest determinism`: the gate runs above, and `title-load-game-loop` 10/10.
- `make test-sweep`: 19 pass, 4 crash as in the baseline (`0x02`, `0x03`, `0x0D`, `0x0E` when
  forced), and `0x09` unreached in one loaded run, which passed 3/3 alone.
- Both builds compile: `build-null` (`-DOGRE_USE_RT64=OFF`) and `build-dist` (RT64), clang-cl.
- `make web` was not run: Emscripten is not installed on this machine. Of the changed files
  only `app/src/settings.cpp` is in the browser source list, and it gains a `track` setting with
  no new include.
- The workflow `.github/workflows/test-unit.yml` has not run on GitHub yet.

Not tested: a person pressing keys `1`/`2` during a tracked session (the console `bookmark`
and `shot` paths were tested); the crash finalisation path; the GPU-build `shot` → PNG
conversion end to end; the world-map signature (`cur`/`aux` in scene `0x05`), because the only
save resumes into a mission.

## Files

New: `app/src/input_record.{hpp,cpp}`, `app/src/track_session.{hpp,cpp}`, `app/src/dl_hash.hpp`,
`tools/ogretest.py`, `tools/ogretest/` (16 modules), `tests/unit/` (11 test files and 2 helpers),
`tests/manifests/` and `tests/recordings/` (6 tests), `tests/baselines/sweep.json`,
`tests/baselines/coverage-trend.jsonl`, `.github/workflows/test-unit.yml`,
`docs/guides/testing.md`, this handoff.

Changed: `app/src/sdl_platform.{hpp,cpp}`, `app/src/main.cpp`, `app/src/null_renderer.cpp`,
`app/src/crash_log.{hpp,cpp}`, `app/src/settings.{hpp,cpp}`, `app/CMakeLists.txt`, `Makefile`,
`tools/rdram.py`, `docs/guides/app-build.md`, `docs/reference/runtime.md`,
`docs/reference/addresses.tsv`, `PLAN.md`, `docs/DECISIONS.md`.

`app/src/sdl_platform.cpp`, `PLAN.md`, `docs/DECISIONS.md`, `docs/README.md`,
`app/CMakeLists.txt` also carry session 219's uncommitted window-placement change, which was
kept. `tools/RT64` shows as modified from before this session; it was not touched.

No save is committed. The tests name `suspend-mission1.sav`, which `OGRE_TEST_SAVES` (default
`assets/saves/`, gitignored) must hold. Recording headers have local paths scrubbed.

## Probes

`probe220` was used twice. The seeded-fault check edited `get_input` in
`app/src/sdl_platform.cpp` (three tagged lines that dropped A), then reverted it;
`grep -rl probe220 app/ RecompiledFuncs/ Bank*Funcs/` is empty and `make test` passed 6/6
afterwards. The crash thread's probes lived only in scratchpad copies of the sources and the
runtime.

## Open

1. The audio race above. Run the `memcmp` experiment, then apply the candidate fix behind a
   measurement, then re-run the gate from check 1. Until then the gate stands at 34/35.
2. Questions 4 to 10 of the plan are still open for the developer (sound on for tracked play,
   keys 1/2, the long route, mission and battle state words, golden screenshots, ROM location,
   browser scope).
3. More saves widen what can be tested: a world-map save would exercise the scene `0x05`
   signature and the L4 map check.
4. Pull request 2 (the AGENTS.md rule 9 and 11 rewrite) is a separate draft; this tree's
   `AGENTS.md` still has the old rules.

## Continued (2026-12-06/07)

- **A world-map save exists.** `assets/saves/world-map-sombra1.sav` (sha256 `4107adad…`) was
  made on the GPU build from a blank battery: New Game, A through the opening (scene `0x05`
  at the 62nd press at speed 4), then the map's `R` menu → Save → slot 1 → Yes. The Load Game
  book reads GAME DATA 1 as "Magnus / Prologue / Alba / 0:18:23", and A loads the map
  (`0x05`, Sombra 1). `tools/sramsave.py check` validates both slots and the map record.
- **`load-game-to-map-cursor` is the seventh test** (smoke set): Load Game → map, D-pad
  right/right/down/left and a stick push. 15 distinct `cur` values; promote 3/3 and 10/10
  replays with no poll variance in the map segments. Its display-list checks: 88 of 90
  hashes match (segments 17, 30, 35 10/10; segments 12 and 23 9/10). This replaces "the
  map is not reachable" in the L4 row.
- **Online saves.** GameFAQs hosts five N64 saves (36 KB DexDrive files) and returns 403 to
  automated clients; it was not bypassed. The Chrome extension could not be used because it
  is signed into a different claude.ai account than Claude Code. The developer's other
  machine holds five saves the docs name (`docs/guides/testing.md` "Test saves").
- **The vendored trees on this machine do not match the repo's patches.** `make patch-check`
  fails for `patches/n64modernruntime-ob64.patch`, `n64modernruntime-n64recomp.patch` and
  `n64recomp-ob64.patch` (RT64 matches). `tools/N64ModernRuntime` lacks `rsp_task_mutex`
  and the browser's inline audio block, and the patch applies neither forward nor in
  reverse. Every Windows build here, including the harness measurements, ran on an older
  runtime than the repo describes. `make patch-fix` does not sync them: it rewrites
  `patches/*.patch` from the trees (`tools/patchcheck.py:39`), so here it would replace the
  newer patches with this machine's older state. Syncing means resetting each vendored tree
  to its upstream commit and applying the patch with `git apply`, then rebuilding.
- **The audio race fix is a separate pull request** on branch `fix/native-audio-sync-task`,
  built in its own worktree against a clean runtime copy with the repo's patch applied.
- **The open questions** (plan questions 4-10 and this handoff's Open list) were answered by
  a Fable thread and fact-checked by an Antigravity (Gemini) agent; the results are in the
  session's scratchpad and summarised to the developer.
- **Tracking keys ignore the Esc overlay.** An Antigravity (Gemini) fact check found that
  keys `1`/`2` dropped a bookmark or shot while the overlay was open (where a rebind can be
  a digit). `test_hooks_tick` in `app/src/sdl_platform.cpp` now requires
  `!overlay_visible()`, as the speed keys do. Both builds compile; `make test-smoke` passes.
- **The audio race fix is pull request 3** (https://github.com/OmegaSyrus/ogre-battle-64-recomp/pull/3,
  branch `fix/native-audio-sync-task`, from `main`). The native build now runs `M_AUDTASK` on the
  submitting thread as the browser already did; the dummy reply for `0x800C49E8` is gone;
  `OGRE_AUDIO_INLINE=0` restores the old path. Its probe found early waits on 100% of audio
  tasks before the fix (the dummy fires once at boot and leaves one surplus reply) and 0 after;
  20 trace-hooks boots of the fix had 0 bails and 0 crashes. The tie to the `func_80087A90`
  crash is still not shown, the title arrives ~0.45 s later at 1x, and the save repeatability
  gate has not been re-run on it. The PR adds Open work 27 as closed, which will conflict with
  this tree's uncommitted item 27 when both land.
