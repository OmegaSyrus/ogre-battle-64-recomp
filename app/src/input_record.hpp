#pragma once

// Input recording and state-anchored replay (OGRE_INPUT_RECORD /
// OGRE_INPUT_REPLAY), and the recording half of a tracking session.
//
// The design is session 70's (docs/HANDOFF-2026-09-17-session70.md, sections
// 4-5): the game polls input about once per VI retrace, and two runs reach the
// same state at different absolute frames, so a recording is a list of
// (state signature, input, poll count) segments and a replay is anchored on the
// signature, not on a frame index. The file format, the signature, the replay
// rule and the stdout lines are fixed by the ogretest interface spec.
//
// Threads: `poll` runs on the game thread inside the app's get_input callback.
// It never writes a file: it pushes events onto a mutex-protected queue that
// the main thread writes out in `drain` (called from the SDL pump). The replay
// player's `[replay]` lines are printed on the game thread with that mutex held.
//
// This file and input_record.cpp read no clock. Anything that needs wall time
// (session folder names, UTC stamps) lives in track_session.cpp.

#include <atomic>
#include <cstdint>
#include <string>
#include <vector>

namespace ogre {
namespace input_record {

// The two output files a run can have at once: the OGRE_INPUT_RECORD file and
// the tracking session's recording.jsonl.
enum Sink : int {
    kSinkRecord = 0,
    kSinkTrack = 1,
    kSinkCount = 2,
};

// The live input path for one controller: the keyboard, the pads, the
// console's `press` and the mouse hooks, merged (sdl_platform.cpp).
using LiveInput = bool (*)(int controller, uint16_t* buttons, float* x, float* y);

// Non-zero while a recording sink or the replay player is on. get_input reads
// it with one relaxed load and calls `poll` only when it is set.
extern std::atomic<uint32_t> g_active;
inline bool active() {
    return g_active.load(std::memory_order_relaxed) != 0;
}

// Game thread, controller 0. Samples the signature, produces the input (the
// replay segment while a replay is on, `live` otherwise) and records what the
// game receives. Returns get_input's "connected" value.
bool poll(int controller, uint16_t* buttons, float* x, float* y, LiveInput live);

// --- main thread ------------------------------------------------------------

// The enabled mod ids, for the header's `mods` field. Set before a sink starts.
void set_mods(const std::vector<std::string>& mods);

// Opens `path`, writes the header line and starts recording into it. `source`
// is "record" or "track". Returns false with `error` set when the file cannot
// be opened.
bool start_recording(Sink sink, const std::string& path, const char* source, bool replayable,
                     std::string& error);
// Closes the open segment into this sink, writes its end line and closes it.
void stop_sink(Sink sink, const char* reason, int code);
bool sink_open(Sink sink);
bool recording();

// Loads a recording and arms the player. Prints `[replay] start ...` and the
// header warnings. Returns false with `error` set when the file is unusable.
bool start_replay(const std::string& path, std::string& error);
bool replaying();

// Writes the queued lines to every open sink and flushes them.
void drain();

// A `taint` line in every open sink, or only in `only_sink` (`w`, `load`,
// `scene`, `speed`, `track-midrun`). `reason` must be a string literal.
void taint(const char* reason, int only_sink = -1);

// Queues a bookmark. The `mark` line is written by the next controller-0 poll,
// which is where its segment position and probes are defined. `shot` is the
// shot prefix to put in the line ("" when no capture was taken). Returns the
// bookmark number (1, 2, ...).
int bookmark(const std::string& note, const std::string& shot);
// The number the next bookmark will get.
int next_bookmark_number();

// True once the replay player has asked for the process to end
// (OGRE_REPLAY_EXIT=1): `code` is 0 after `[replay] ok` and 3 after a mismatch.
bool exit_requested(int& code, bool& mismatch);

// Closes every sink with an end line: quit, window close, bounded exit.
void finish(const char* reason, int code);

// Crash path: best effort, never blocks. Writes the queued lines, the open
// segment and an end line `reason=crash` with raw writes, if the queue lock is
// free.
void crash_finish();

// JSON string escaping, shared with track_session.cpp.
std::string json_escape(const std::string& text);

// The header fields that describe the build, also written to session.json.
const char* renderer_name();
const char* audio_name();
std::string rom_hash_text();

}  // namespace input_record
}  // namespace ogre
