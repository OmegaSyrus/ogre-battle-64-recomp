// Tracking sessions (see track_session.hpp).

#include "track_session.hpp"

#include "input_record.hpp"
#include "settings.hpp"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <random>
#include <string>
#include <system_error>

#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
#include <process.h>
#include <sys/stat.h>
#else
#include <fcntl.h>
#include <unistd.h>
#endif

// Defined in librecomp/src/recomp.cpp: the RDRAM base handed to the game.
extern "C" uint8_t* ultramodern_get_rdram_base();

namespace ogre {
namespace track {
namespace {

namespace fs = std::filesystem;

bool g_active = false;
bool g_midrun = false;
fs::path g_pref_dir;
fs::path g_battery;
fs::path g_dir;
std::string g_created;
std::string g_start_save;  // "start/start.sav" or empty

// Fixed buffers for the crash path, which must not allocate.
char g_raw_dir[1024] = {};
char g_raw_battery[1024] = {};

void copy_fixed(char* out, size_t size, const std::string& text) {
    const size_t length = text.size() < size - 1 ? text.size() : size - 1;
    memcpy(out, text.data(), length);
    out[length] = '\0';
}

// UTC now. `for_name` gives the folder-name form `yyyy-mm-ddThh-mm-ssZ`,
// otherwise ISO 8601 `yyyy-mm-ddThh:mm:ssZ`.
std::string utc_now(bool for_name) {
    const std::time_t now = std::time(nullptr);
    std::tm utc{};
#if defined(_WIN32)
    gmtime_s(&utc, &now);
#else
    gmtime_r(&now, &utc);
#endif
    char text[32];
    std::strftime(text, sizeof(text), for_name ? "%Y-%m-%dT%H-%M-%SZ" : "%Y-%m-%dT%H:%M:%SZ", &utc);
    return text;
}

bool copy_if_present(const fs::path& from, const fs::path& to) {
    std::error_code ec;
    if (!fs::is_regular_file(from, ec)) {
        return false;
    }
    fs::copy_file(from, to, fs::copy_options::overwrite_existing, ec);
    if (ec) {
        fprintf(stderr, "[track] could not copy %s to %s: %s\n", from.string().c_str(),
                to.string().c_str(), ec.message().c_str());
        return false;
    }
    return true;
}

void write_session_json(const char* end_reason, int code) {
    const fs::path path = g_dir / "session.json";
    FILE* file = fopen(path.string().c_str(), "wb");
    if (file == nullptr) {
        fprintf(stderr, "[track] could not write %s\n", path.string().c_str());
        return;
    }
    using input_record::json_escape;
    std::string text = "{\"format\":1,\"created\":\"" + g_created + "\",\"source\":\"track\"," +
                       "\"replayable\":" + (g_midrun ? "false" : "true") + ",\"rom\":\"" +
                       input_record::rom_hash_text() + "\",\"renderer\":\"" +
                       input_record::renderer_name() + "\",\"speed\":" +
                       std::to_string(ogre::game_speed()) + ",\"recording\":\"recording.jsonl\"," +
                       "\"start_save\":\"" + json_escape(g_start_save) + "\",\"shots\":\"shots\"";
    if (end_reason != nullptr) {
        text += ",\"ended\":\"" + utc_now(false) + "\",\"end_reason\":\"" + end_reason +
                "\",\"code\":" + std::to_string(code) + ",\"end_save\":\"end.sav\"";
    }
    text += "}\n";
    fwrite(text.data(), 1, text.size(), file);
    fclose(file);
}

// Creates the folder and its start files, and opens the track sink.
bool begin(const fs::path& dir, bool midrun, std::string& message) {
    std::error_code ec;
    fs::create_directories(dir / "start", ec);
    fs::create_directories(dir / "shots", ec);
    if (ec) {
        message = "could not create " + dir.generic_string() + ": " + ec.message();
        return false;
    }
    g_dir = dir;
    g_midrun = midrun;
    g_created = utc_now(false);
    g_start_save = copy_if_present(g_battery, dir / "start" / "start.sav") ? "start/start.sav" : "";
    copy_if_present(g_pref_dir / "settings.cfg", dir / "start" / "settings.cfg");
    copy_if_present(g_pref_dir / "controls.cfg", dir / "start" / "controls.cfg");
    copy_if_present(g_pref_dir / "mods.json", dir / "start" / "mods.json");
    write_session_json(nullptr, 0);
    std::string error;
    if (!input_record::start_recording(input_record::kSinkTrack,
                                       (dir / "recording.jsonl").generic_string(), "track", !midrun,
                                       error)) {
        message = error;
        return false;
    }
    if (midrun) {
        input_record::taint("track-midrun", input_record::kSinkTrack);
    }
    copy_fixed(g_raw_dir, sizeof(g_raw_dir), dir.generic_string());
    copy_fixed(g_raw_battery, sizeof(g_raw_battery), g_battery.string());
    g_active = true;
    message = dir.generic_string();
    return true;
}

fs::path new_session_dir() {
    std::random_device device;
    char suffix[8];
    snprintf(suffix, sizeof(suffix), "%04x", static_cast<unsigned>(device() & 0xFFFFu));
    return g_pref_dir / "sessions" / (utc_now(true) + "-" + suffix);
}

// --- crash-path raw I/O --------------------------------------------------------

#if defined(_WIN32)
int raw_open_read(const char* path) { return _open(path, _O_RDONLY | _O_BINARY); }
int raw_open_trunc(const char* path) {
    return _open(path, _O_WRONLY | _O_CREAT | _O_TRUNC | _O_BINARY, _S_IREAD | _S_IWRITE);
}
int raw_read(int fd, void* buf, unsigned n) { return _read(fd, buf, n); }
int raw_write(int fd, const void* buf, unsigned n) { return _write(fd, buf, n); }
void raw_close(int fd) { _close(fd); }
#else
int raw_open_read(const char* path) { return ::open(path, O_RDONLY); }
int raw_open_trunc(const char* path) { return ::open(path, O_WRONLY | O_CREAT | O_TRUNC, 0644); }
int raw_read(int fd, void* buf, unsigned n) { return static_cast<int>(::read(fd, buf, n)); }
int raw_write(int fd, const void* buf, unsigned n) { return static_cast<int>(::write(fd, buf, n)); }
void raw_close(int fd) { ::close(fd); }
#endif

void raw_write_all(int fd, const uint8_t* data, size_t size) {
    while (size > 0) {
        const unsigned chunk = size > 65536 ? 65536u : static_cast<unsigned>(size);
        const int n = raw_write(fd, data, chunk);
        if (n <= 0) {
            return;
        }
        data += n;
        size -= static_cast<size_t>(n);
    }
}

void join_fixed(char* out, size_t size, const char* dir, const char* name) {
    size_t used = 0;
    for (const char* part : {dir, "/", name}) {
        for (const char* c = part; *c != '\0' && used + 1 < size; c++) {
            out[used++] = *c;
        }
    }
    out[used] = '\0';
}

void raw_copy(const char* from, const char* to) {
    const int in = raw_open_read(from);
    if (in < 0) {
        return;
    }
    const int out = raw_open_trunc(to);
    if (out >= 0) {
        uint8_t buffer[8192];
        int got = 0;
        while ((got = raw_read(in, buffer, sizeof(buffer))) > 0) {
            raw_write_all(out, buffer, static_cast<size_t>(got));
        }
        raw_close(out);
    }
    raw_close(in);
}

}  // namespace

void init(const std::filesystem::path& pref_dir, const std::filesystem::path& battery) {
    g_pref_dir = pref_dir;
    g_battery = battery;
    bool on = ogre::track_setting();
    fs::path dir;
    if (const char* env = getenv("OGRE_TRACK"); env != nullptr && env[0] != '\0') {
        const std::string value = env;
        if (value == "0" || value == "off" || value == "false" || value == "no") {
            on = false;
        } else if (value == "1" || value == "on" || value == "true" || value == "yes") {
            on = true;
        } else {
            on = true;
            dir = value;
        }
    }
    if (!on) {
        return;
    }
    if (dir.empty()) {
        dir = new_session_dir();
    }
    std::string message;
    if (begin(dir, false, message)) {
        fprintf(stderr, "[track] session %s\n", message.c_str());
    } else {
        fprintf(stderr, "[track] session not started: %s\n", message.c_str());
    }
    fflush(stderr);
}

bool start_midrun(std::string& message) {
    if (g_active) {
        message = "already tracking: " + g_dir.generic_string();
        return false;
    }
    if (g_pref_dir.empty()) {
        message = "the config directory is not known yet";
        return false;
    }
    return begin(new_session_dir(), true, message);
}

void stop(const char* reason, int code) {
    if (!g_active) {
        return;
    }
    g_active = false;
    input_record::stop_sink(input_record::kSinkTrack, reason, code);
    copy_if_present(g_battery, g_dir / "end.sav");
    write_session_json(reason, code);
    g_raw_dir[0] = '\0';
    fprintf(stderr, "[track] session ended (%s): %s\n", reason, g_dir.generic_string().c_str());
    fflush(stderr);
}

bool active() {
    return g_active;
}

std::string shots_dir() {
    return g_active ? (g_dir / "shots").generic_string() : std::string();
}

std::string session_dir() {
    return g_active ? g_dir.generic_string() : std::string();
}

void on_crash(const char* error_log_path) {
    input_record::crash_finish();
    if (g_raw_dir[0] == '\0') {
        return;
    }
    char path[1200];
    // error.log and the battery as it is now, copied with raw reads and writes.
    if (error_log_path != nullptr && error_log_path[0] != '\0') {
        join_fixed(path, sizeof(path), g_raw_dir, "error.log");
        raw_copy(error_log_path, path);
    }
    if (g_raw_battery[0] != '\0') {
        join_fixed(path, sizeof(path), g_raw_dir, "end.sav");
        raw_copy(g_raw_battery, path);
    }
    // The memory image: the whole 8 MiB RDRAM, the format tools/rdram.py reads.
    if (const uint8_t* rdram = ultramodern_get_rdram_base()) {
        join_fixed(path, sizeof(path), g_raw_dir, "crash-rdram.bin");
        const int out = raw_open_trunc(path);
        if (out >= 0) {
            raw_write_all(out, rdram, 0x800000);
            raw_close(out);
        }
    }
}

}  // namespace track
}  // namespace ogre
