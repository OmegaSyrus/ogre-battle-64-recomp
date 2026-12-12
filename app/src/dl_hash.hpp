#pragma once

// The display-list hash of the headless build (app/src/null_renderer.cpp).
//
// The null renderer draws nothing. In place of a picture it hashes what the game
// submitted: for every graphics task, the command words of its display list, in
// execution order, keyed by the task's microcode. The ucode is identified by the
// XXH3-64 of its text, the way RT64's GBIManager::getGBIForUCode does it
// (docs/guides/emulator-first.md §3). Only the GBI families that hash identifies
// are walked; an unknown ucode gets the hash 0.
//
// The recorder (input_record.cpp) reads the last value on the game thread.
// Defined only in the null renderer: the RT64 build does not compute it.

#include <cstdint>

extern "C" {

// The last graphics task's display-list hash, its ucode key, and the number of
// graphics tasks hashed so far. `ucode` is the RT64 database hash of the task's
// ucode text, or the XXH3-64 of the first `ucode_size` bytes when it matches no
// known entry. Returns false before the first task.
bool ogre_dl_last(uint64_t* ucode, uint64_t* hash, uint64_t* tasks);

// Whether any task numbered `first_task` or later (tasks are numbered from 1 in
// submission order; ogre_dl_last's `tasks` is the last number) had this ucode
// key and hash. Returns 1 when found, 0 when not, and -1 when those tasks have
// left the ring of recent tasks (128). `tasks_seen` receives how many tasks the
// search covered.
int ogre_dl_seen_since(uint64_t first_task, uint64_t ucode, uint64_t hash, uint64_t* tasks_seen);

uint64_t ogre_dl_last_hash();
uint64_t ogre_dl_last_ucode();

}  // extern "C"
