# Session 228 handoff — upstream merged into the harness branch, trees resynced, a bug hunt from two saves

> **Summary.** Session 228 handoff — **upstream merged into the harness branch, trees resynced, a bug hunt from two saves.** Upstream `origin/main` (`29d4436`, 31 commits) was merged into the local branch `session-harness`, which holds the window-placement work (session 225) and the test harness (session 226). The vendored trees were reset to their pinned commits and the patches applied, the game code was regenerated, and both builds were rebuilt. The suite passes 7/7 after one test was re-recorded, the sweep matches its baseline, and a bug hunt on the GPU build from the two saves found no crash and four issues.

## Goal

Bring the local tree up to upstream, confirm the harness still holds, then run the saves through
the game looking for faults.

## Result

### The merge

- `main` was fast-forwarded to `origin/main` `29d4436`. The local work was committed on
  `session-harness` as `b1a6dca`, and upstream was merged into it as `37616b2`.
- Upstream already had sessions 219-224, so this branch's sessions were renumbered: window
  placement is 225 (`HANDOFF-2026-12-03-session225.md`), the harness is 226
  (`HANDOFF-2026-12-04-session226.md`).
- Conflicts: `app/src/main.cpp` (both sides fixed the dropped Windows redirect; upstream's
  helpers are kept and also bind a missing handle to NUL), `app/src/null_renderer.cpp`
  (upstream's display-list counter and the harness's hash both kept), `Makefile` (test targets
  and `preflight`), and the docs. Upstream split `docs/guides/app-build.md`, so the harness's
  `OGRE_*` rows now live in `docs/guides/env-knobs.md`.
- `tools/docindex.py` sorted `Path` objects. A `WindowsPath` compares case-insensitively, so
  `make docs-index` reordered the `WEB-PORT*.md` rows on Windows and `make docs-check` failed.
  It now sorts by file name.

### The vendored trees

`make patch-check` failed for three of five patches before this session: every Windows build
had run on an older runtime than `patches/` describes. Each tree was stashed (one `git stash`
per tree, "pre-sync 2026-12-12 (session 227)"), returned to its pinned commit, and patched with
`git apply`: `tools/N64ModernRuntime` `589bbf0` and its `N64Recomp`, `tools/N64Recomp`
`81213c1`, `tools/RT64` `4337374` and plume. `patch-check` now passes except
`patches/n64recomp-ob64.patch`, whose hunks apply 1 and 25 lines away from where they were
written: it was made against another N64Recomp commit. `N64Recomp.exe` and `RSPRecomp.exe` were
rebuilt, `make bank-recomp && make recomp && make bank-recomp` ran with the MIPS binutils in
`%LOCALAPPDATA%\ogre-toolchain\binutils` on `PATH` (18 s, bank unit AI is new, cross-bank check
OK), and both builds were rebuilt.

### Regression checks

- `make test-unit`: 149 pass.
- `make test`: 6/7 at first. `load-game-to-map-cursor` failed `kind=timeout key=cur`.
  Holding Right on the world map moved the cursor 64 px per step in the session 226 recording
  (188, 252, 316, then 272) and moves it a few pixels per poll on this build (+1, +2, +2, +3,
  +5, +8, +11, then +8 to 276). Session 70 measured that the map cursor integrates a small
  delta per retrace, and `app/src/map_cursor.hpp` documents the game's own x clamp `0x28..0x110`,
  which 316 exceeds. The session 226 Windows build ran the stale trees and the old static
  binding of `0x80197B90` (upstream `9b5b908` dispatches it). The test was re-recorded: 74
  segments, 51 cursor positions, 13/13 replays.
- `make test-sweep`: 20 pass, 4 forced-scene crashes, 0 regressed against the baseline.
- Display-list hashes: every title segment (`0x04`) now differs in 6/6 replays of
  `title-load-game-loop`; boot and Load Game segments match. Upstream `babe5ba` removed the
  title fog rewrite, so the title's display list is different. The recordings' title hashes
  are stale; they are report-only.

### Bug hunt

Six bounded runs on `build-dist` with `world-map-sombra1.sav` and `suspend-mission1.sav`:
title, Stereo, the map's `R` menu (Organize, Hugo Report, Settings, Save), Alba, Tenne Plains
and the natural route into the mission, the mission field, unit commands, Status, the mission
`R` menu, the Organize Screen from both, two 60 s idles, a battle, and the Tutorial.
`tools/runlog.py --check` passes on every log; no crash or hang. Run folders are under
`debug/out/session227/bughunt/` (local, gitignored).

| # | Finding | Class | Repro | Listed |
|---|---|---|---|---|
| 1 | Load Game book: dark 1 px dashes on the right page | visual | every run, and the committed proof `native-load-game-prologue.png` | new, `docs/BACKLOG.md` §2 |
| 2 | 17 `processDisplayLists` lines over 100 ms (worst 510 ms) in `0x03`/`0x06` | log | 1 of 2 runs of the route | added to the Windows hitch item |
| 3 | The title menu drops to the attract loop (`0x0B`/`0x0C`) about 18.6 s after it opens, while buttons are being pressed | input | 3 of 3 | needs the developer |
| 4 | One boot logged `[scene] id=0x19E8 descriptor=0x4D555349` ("MUSI"), boot data read as a scene | log | 1 of 6 | the logger in `app/src/bank_overlays.cpp:529-534` prints the id before the descriptor is valid |

Questions for the developer (AGENTS.md rule 1), each with a screenshot in the run folders:

- Does retail leave the title menu for the attract loop while the player is pressing buttons?
- On the Organize Screen, should the D-pad move anything before the first A? The session 69
  proof shows a name plate in the first view, and this build draws none until A.
- The mission `R` menu shows seven entries (Dispatch, Organize Screen, Use Item, Elem Pedra,
  Settings, Mission Objective, Suspend); `docs/scenes.md` lists the tutorial's. After Mission
  Objective and B it stays open with R released.
- Settings shows no "Legion indicator" row on the map or in the mission.
- A on Alba (the party's own town) does nothing on the map.

## Files

- Commits on `session-harness`: `b1a6dca` (sessions 225 and 226), `37616b2` (the merge, the
  renumbering, the docindex sort, the re-recorded map test, PLAN Open work 27/28), and this
  session's docs commit.
- This session: `docs/BACKLOG.md`, `docs/HANDOFF-2026-12-12-session228.md`, `docs/README.md`.
- Local branch `fix/native-audio-sync-task-v2` (`a197037`, worktree
  `debug/out/session227/pr3-wt`): PR #3 rebased onto `29d4436`, now only the native inline-audio
  path; not pushed. The worktree holds junctions into this tree; delete them with
  `(Get-Item <path>).Delete()` before `git worktree remove`.

No probes. Nothing was pushed.
