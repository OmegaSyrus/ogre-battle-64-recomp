# Session 221 handoff — the native build runs the audio task on the submitting thread

> **Summary.** Session 221 handoff — **the audio thread no longer runs a task ahead of the microcode.** The runtime's bring-up dummy reply on the audio task queue `0x800C49E8` fires once at boot and leaves one extra reply in the queue, so every later wait of the audio thread `func_80080F78` returned before its own task finished (2250 of 2250 waits in a 40 s trace-hooks boot). With the dummy removed and the task still on the SP task thread, 98 of 2250 waits were early, because `sp_complete()` posts the same message for graphics and audio tasks. The runtime now runs `M_AUDTASK` on the game thread that submits it in the native build, as the browser build has since session 205, and the dummy is deleted: 0 early waits and 0 lists changed in every run, against 2 and 4 lists rewritten mid-task in the baseline under CPU load. 20 of 20 trace-hooks boots reached the title with no audio bail and no crash. The title arrives about 0.45 s later at 1x (27.15-27.19 s against 26.72-26.77 s).

## Goal

Close the audio race that session 220 measured (the developer's
`docs/HANDOFF-2026-12-04-session220.md`, "The crash: the audio thread runs one
task ahead", uncommitted in the developer's tree when this session started), as
a pull request separate from the session 219/220 harness work.

## Result

The fix is in `patches/n64modernruntime-ob64.patch`:

- `ultramodern/src/events.cpp`, `submit_rsp_task`: the inline `M_AUDTASK` path
  that session 205 added under `#if defined(__EMSCRIPTEN__)` now runs in both
  builds. The task runs on the submitting game thread, and `sp_complete()` is
  queued after `run_task` returns. `OGRE_AUDIO_INLINE=0` still restores the task
  thread path; it is now documented in `docs/guides/app-build.md`.
- `ultramodern/src/mesgqueue.cpp`, `do_recv`: the dummy reply for `0x800C49E8`
  ("`[dbg] audio-response queue 0x800C49E8 blocked; queuing dummy response`") is
  deleted. Its comment described a runtime with no audio microcode; the
  microcode has been recompiled since session 75.
- `librecomp/src/rsp.cpp`: unchanged code. The comment on `rsp_task_mutex` now
  says that audio tasks run on the submitting thread in both builds. The mutex
  stays, because njpeg tasks on the task thread share the same DMEM image.
- `app/src/rsp.cpp`'s `audio_ucode_guard` is unchanged.

The browser build gets the dummy removal too. It was not built or run in this
session (no Emscripten SDK on this machine); see "Not tested".

### Instruction-level evidence

From `build/ogrebattle64.elf`, disassembled with rabbitizer (no MIPS objdump on
this machine):

- `func_80080F78` copies the list pointer and size into the task at `0x800C4B50`
  (`sw` to `0x800C4B90`/`0x800C4B94`), calls `func_80093810` (`osSendMesg`) with
  `a0 = 0x800E8B14`, `a1 = 0x800C4B50`, `a2 = 1` at `0x80080FD4`, then
  `func_800936E0` (`osRecvMesg`) with `a0 = 0x800C49E8`, `a1 = 0`, `a2 = 1` at
  `0x80080FE8`.
- `func_80089200` receives a task on `0x800E8B14` (`0x8008923C`), reads the SP
  status (`func_800939F0`, `andi 0x202`), loads and starts the task
  (`func_80093A00`, `func_80093C0C` at `0x800892B4`/`0x800892C0`), waits on
  `0x800E8BBC` (`s3 + 0xA8`, `0x800892D0`), and sends `task+0x54` to the queue
  at `task+0x50` (`0x80089318`-`0x80089324`).
- Every audio task's `data_ptr` is `0x80136110`, `data_size` `0x520`
  (`[rsp] task type=2 ... data_ptr=0x80136110 data_size=0x520` in every run).

The runtime side: `sp_complete()` posts `events_context.sp.mq`/`msg` for a
graphics task at `send_dl` (gfx thread) and for an audio task after `run_task`
(task thread). `osSpGetStatus` always returns `SP_STATUS_HALTED`
(`librecomp/src/sp.cpp`).

### A correction to session 220

Session 220 reported early wakes on "~99%" of tasks. The dummy fires once per
run: each baseline log has exactly one `audio-response queue 0x800C49E8 blocked`
line and one `delivering direct send to queue 0x800C49E8` line, at boot. After
that the queue always holds the previous task's reply when `func_80080F78`
reaches its `osRecvMesg`, so the thread never blocks again and every wait is
early (`wake_before_finish` = all waits in every baseline run below). The dummy
is a permanent one-reply offset, not a per-task event.

## Measurements

`probe220b` (tagged, in a scratch copy of the runtime only) counted, per audio
task, whether the bytes at `data_ptr` changed between `run_task` entry and exit
(`changed`), and, per return from `osRecvMesg(0x800C49E8)`: whether the number
of finished audio tasks was below the number of waits (`before finish`), and
whether a submitted audio task had not finished (`in flight`). Boot runs, no
input, `OGRE_NO_AUDIO=1`, headless build, one game run at a time.

| run | build | tasks | changed | waits before finish | waits while in flight |
|---|---|---|---|---|---|
| `OGRE_SPEED=4`, 20 s | baseline | 4500 | 0 | 4500 | 4500 |
| `OGRE_SPEED=4`, 20 s | fix | 4500 | 0 | 0 | 0 |
| `OGRE_SPEED=4`, 20 s | fix, `OGRE_AUDIO_INLINE=0` | 4500 | 0 | 350 | 350 |
| `OGRE_TRACE_HOOKS=1`, 40 s | baseline | 2250 | 0 | 2250 | 2250 |
| `OGRE_TRACE_HOOKS=1`, 40 s | fix | 2250 | 0 | 0 | 0 |
| `OGRE_TRACE_HOOKS=1`, 40 s | fix, `OGRE_AUDIO_INLINE=0` | 2250 | 0 | 98 | 98 |
| trace hooks + 40 busy loops, 40 s, run 1 | baseline | 1750 | 2 | 1750 | 354 |
| trace hooks + 40 busy loops, 40 s, run 1 | fix | 1250 | 0 | 0 | 0 |
| trace hooks + 40 busy loops, 40 s, run 2 | baseline | 1500 | 4 | 1500 | 108 |
| trace hooks + 40 busy loops, 40 s, run 2 | fix | 2250 | 0 | 0 | 0 |

The counts are the last periodic line (every 250 tasks). The fix rows report one
fewer wait than tasks because the last task's wait had not returned at the
report. The busy-loop runs are 40 shell loops on a 32-thread machine; boot
progress under that load varied by run for both builds (base run 2 and fix run 1
were still in scene `0x0A` at 40 s), so their task counts are not comparable.

The `OGRE_AUDIO_INLINE=0` rows separate the two sources: with the dummy gone, the
shared `OS_EVENT_SP` completion alone released 350 of 4500 and 98 of 2250 waits
early.

Runs of the binaries without the probe:

| check | baseline | fix |
|---|---|---|
| `[dbg] audio-response ... dummy` lines per run | 1 | 0 |
| audio tasks submitted in 20 s at 1x (`OGRE_RSP_TRACE=1`) | 1167 | 1167 |
| save route: title / `0x12` / `0x03` (ms) | 26735 / 29452 / 37984 | 27203 / 30919 / 39452 |
| boot, 1x, title `id=0x0004` (ms), three runs | 26717, 26769, 26718 | 27184, 27152, 27185 |
| boot, 1x, scene `0x0A` (ms), three runs | 10419, 10436, 10417 | 10651, 10619, 10653 |
| 20 boots, `OGRE_TRACE_HOOKS=1`, 35 s | not run | 20/20 title (27184-29268 ms), 0 bails, 0 crashes |
| RT64 build, boot 35 s | not run | title at 28167 ms, `api=1` |

The save route was `OGRE_SAVE=<copy of assets/saves/suspend-mission1.sav>
OGRE_SAVE_RESET=1 OGRE_TAP_MS=1500
OGRE_TAP_SCENE_BUTTON="title:start:6,0x12:a:6,0x03:a:2"` with a fresh
`OGRE_PREF_DIR`. The counts `title:start:2,0x12:a:2` stalled the baseline at the
title (both Starts landed before the title took input), so the counts were
raised; the route is the same.

The fix reaches scene `0x0A` 0.2 s later and the title 0.45 s later at 1x, in
all three pairs. The audio task rate is the same (1167 in 20 s). The cause of
the delay is not established. The audio task now runs on the task manager's game
thread, so that thread holds the cooperative scheduler for the length of each
task; that is a candidate, not a measurement.

## Not tested

- The browser build (`make web`; rule 15). This machine has no Emscripten SDK.
  The browser already ran audio inline; the change for it is the dummy removal.
  `.github/workflows/wasm.yml` compiles the target in CI when the data bundle is
  configured.
- Audio output. Every run had `OGRE_NO_AUDIO=1`; the microcode ran, but no
  device played the buffers.
- macOS and Linux builds.
- The `func_80087A90` crash from session 220. No run in this session produced an
  audio bail, in either build, so the link between a rewritten list and that
  bail is still not proven. The race that could produce it is gone.
- The save repeatability gate of session 220 (the developer's harness is not in
  this branch).

## How it was built

`main` (`1f85c81`) in a separate worktree. The runtime is a clean clone of
`tools/N64ModernRuntime` at `589bbf0` with its submodules, plus
`patches/n64modernruntime-ob64.patch` and
`patches/n64modernruntime-n64recomp.patch` applied with `git apply`; the
developer's checkout of the runtime does not match the tracked patch, so it was
not used. `tools/RT64` and `tools/SDL2-static` and the generated code
(`RecompiledFuncs/`, `Bank*Funcs/`, `RspFuncs/`, `build/`,
`app/src/bank_funcs.inc`) came from the main checkout unchanged.
`patches/n64modernruntime-ob64.patch` was regenerated with
`git diff HEAD` in that clone; against the old patch it differs only in the three
hunks above, `git apply --check` passes on a clean `589bbf0`, and
`tools/patchcheck.py` reports the two runtime patches as describing the tree.

Two local-only changes were needed to build and read logs on Windows; neither is
in this branch:

- `app/CMakeLists.txt` at `1f85c81` passes `-include cstdlib` to rabbitizer under
  clang-cl, which fails (`no such file or directory: 'cstdlib'`). The developer's
  uncommitted tree guards it on `CMAKE_CXX_COMPILER_FRONTEND_VARIANT`; that guard
  was applied locally for these builds.
- `app/src/main.cpp` at `1f85c81` reopens stdout on `CONOUT$` after
  `AttachConsole`, so a redirected log is empty. The runs were launched from a
  process with no console, so `AttachConsole` failed and the redirect held. The
  developer's uncommitted tree fixes this in `main.cpp`.

`make docs-index` on Windows reorders the "other docs" block of
`docs/README.md`, because `sorted()` over `WindowsPath` objects ignores case and
`WEB-PORT*.md` moves after `notes-*.md`. The committed order is the POSIX one, so
only the handoff row was kept from the generated output, and `make docs-check` on
this machine reports that one block as stale. The reference pages, the address
registry and the links pass.

## Probes

`probe220b` lived in `ultramodern/src/events.cpp` (counters, a `run_task`
wrapper and `probe220b_on_wake`) and `ultramodern/src/mesgqueue.cpp` (one call
in `osRecvMesg`) of the scratch runtime clone only. Removed by restoring those
files from the clone's base and re-applying the patch and the fix; the final
binary was rebuilt afterwards. `grep -rl probe220b` over the clone's
`ultramodern/`, `librecomp/` and the worktree's `app/` is empty, and the final
headless and RT64 executables contain no `probe220b` string.

## Files changed

- `patches/n64modernruntime-ob64.patch` — the fix.
- `docs/guides/app-build.md` — `OGRE_AUDIO_INLINE=0` row.
- `docs/reference/runtime.md` — the audio task path.
- `docs/reference/addresses.tsv` — `0x80080F78`, `0x80089200`, `0x800C49E8`,
  `0x800E8BBC`, `0x80136110`.
- `PLAN.md`, `docs/DECISIONS.md`, `docs/STATUS-LOG.md`, this handoff, and the
  generated indexes from `make docs-index`.
