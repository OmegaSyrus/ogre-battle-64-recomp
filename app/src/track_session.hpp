#pragma once

// Tracking sessions: `settings.cfg` `track = on`, or `OGRE_TRACK=1` /
// `OGRE_TRACK=<dir>`. A session is a folder under `<config>/sessions/` (or the
// given dir) that holds what a played run needs to become a test: the battery
// the run started from, the settings, the recording, the bookmarks' shots and
// the battery at exit. The recording itself is input_record.cpp's track sink.
//
// This file owns everything that reads the wall clock for the recorder (the
// UTC folder name and the timestamps in session.json), so input_record.cpp
// stays clock-free.

#include <filesystem>
#include <string>

namespace ogre {
namespace track {

// Called once from main after the OGRE_SAVE import and before the game reads
// the battery. Starts a session when the setting or OGRE_TRACK asks for one.
// `battery` is `<config>/saves/<game id>.bin`.
void init(const std::filesystem::path& pref_dir, const std::filesystem::path& battery);

// `track on` from the console: a session that starts mid-run. Its recording is
// `replayable: false` and carries a `track-midrun` taint.
bool start_midrun(std::string& message);

// Ends the session: the track sink's end line, `end.sav`, session.json.
// `track off` passes "track-off"; process exits pass "quit"/"close".
void stop(const char* reason, int code);

bool active();
// `<session>/shots`, or empty when no session is active.
std::string shots_dir();
// `<session>`, or empty.
std::string session_dir();

// Crash path (crash_log's fatal hook): copies error.log and an RDRAM image into
// the session and ends the recordings with `reason=crash`. Raw I/O only.
void on_crash(const char* error_log_path);

}  // namespace track
}  // namespace ogre
