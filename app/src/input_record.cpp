// Input recording and state-anchored replay. See input_record.hpp for the
// threading model and the ogretest interface spec for the formats.
//
// This file must not read a clock: a unit test greps it for the clock calls the
// spec lists. Replay progress is counted in input polls and nothing else.

#include "input_record.hpp"

#include "dl_hash.hpp"
#include "game.hpp"
#include "settings.hpp"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <mutex>
#include <thread>
#include <utility>

#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
#include <sys/stat.h>
#else
#include <fcntl.h>
#include <unistd.h>
extern char** environ;
#endif

// Defined in librecomp/src/recomp.cpp: the RDRAM base handed to the game.
extern "C" uint8_t* ultramodern_get_rdram_base();

namespace ogre {
namespace input_record {

std::atomic<uint32_t> g_active{0};

namespace {

constexpr uint32_t kActiveRecord = 1u;
constexpr uint32_t kActiveReplay = 2u;

constexpr int kFormat = 1;
constexpr int kSigVersion = 1;

// --- guest reads ----------------------------------------------------------------
//
// The runtime byte-reverses RDRAM inside each word. These are the console's
// accessors (sdl_platform.cpp, console_word/console_half/console_byte) and
// tools/rdram.py's rules: a logical word is the host word at `addr - 0x80000000`,
// a logical halfword at an even `addr` is the host halfword at
// `(addr & 0x1FFFFFFE) ^ 2`, and a logical byte is at `addr ^ 3`. A halfword is
// one 16-bit load, so a signature key cannot be torn between two writes.

inline uint32_t guest_word(const uint8_t* base, uint32_t addr) {
    uint32_t value;
    memcpy(&value, base + (addr & 0x1FFFFFFCu), 4);
    return value;
}

inline uint16_t guest_half(const uint8_t* base, uint32_t addr) {
    return *reinterpret_cast<const volatile uint16_t*>(base + ((addr & 0x1FFFFFFEu) ^ 2u));
}

inline uint8_t guest_byte(const uint8_t* base, uint32_t addr) {
    return base[(addr & 0x1FFFFFFFu) ^ 3u];
}

bool in_rdram(uint32_t addr, uint32_t len) {
    return addr >= 0x80000000u && addr < 0x80800000u && len <= 0x80800000u - addr;
}

// --- signature (sig_version 1) ----------------------------------------------------

struct Signature {
    uint16_t scene = 0;
    uint16_t step = 0;
    uint16_t next = 0;
    uint32_t cur = 0;
    uint8_t aux = 0;
};

bool operator==(const Signature& a, const Signature& b) {
    return a.scene == b.scene && a.step == b.step && a.next == b.next && a.cur == b.cur &&
           a.aux == b.aux;
}
bool operator!=(const Signature& a, const Signature& b) {
    return !(a == b);
}

constexpr uint32_t kSceneAddr = 0x800E810Eu;   // g_active_scene_id (D_800E810E)
constexpr uint32_t kStepAddr = 0x8018F1C0u;    // scene-script step
constexpr uint32_t kNextAddr = 0x8018F1C2u;    // scene-script next
constexpr uint32_t kMapStatePtr = 0x80197B18u; // world map state (map_cursor.hpp)

// sig_version 1 keys:
//
//   scene  half 0x800E810E (g_active_scene_id)
//   step   half 0x8018F1C0
//   next   half 0x8018F1C2
//   cur    scene 0x0005: state = word 0x80197B18; if inside RDRAM, the s16 halves
//          state+0x52 (x) and state+0x54 (y) as XXXXYYYY (map_cursor.hpp).
//          Every other scene, including 0x0003: 00000000.
//   aux    scene 0x0005: byte state+0x50 (cursor draw flag). Otherwise 00.
//
// Scene 0x0003 (the mission field) has no anchor words. 0x800E91D0 holds the
// mission cursor only while the cursor runs: during the idle mission intro its
// +0x04/+0x08/+0x0C words alternate between two objects' data on every poll
// (00A00078 aux 02 <-> 00010001 aux 42), so a signature built from them put
// every mission replay one poll out of phase. The block stays a probe
// (`mission_cursor`), compared only at bookmarks.
Signature read_signature(const uint8_t* base) {
    Signature s;
    if (base == nullptr) {
        return s;
    }
    s.scene = guest_half(base, kSceneAddr);
    s.step = guest_half(base, kStepAddr);
    s.next = guest_half(base, kNextAddr);
    if (s.scene == 0x0005) {
        // World map: state[+0x50] u8 draw flag, +0x52/+0x54 s16 cursor x/y.
        const uint32_t state = guest_word(base, kMapStatePtr);
        if ((state & 1u) == 0 && in_rdram(state, 0x56)) {
            const uint16_t x = guest_half(base, state + 0x52u);
            const uint16_t y = guest_half(base, state + 0x54u);
            s.cur = (static_cast<uint32_t>(x) << 16) | y;
            s.aux = guest_byte(base, state + 0x50u);
        }
    }
    return s;
}

// The keys in comparison order.
const char* const kKeyNames[5] = {"scene", "step", "next", "cur", "aux"};

void key_text(const Signature& s, int key, char* out, size_t size) {
    switch (key) {
        case 0: snprintf(out, size, "%04X", s.scene); break;
        case 1: snprintf(out, size, "%04X", s.step); break;
        case 2: snprintf(out, size, "%04X", s.next); break;
        case 3: snprintf(out, size, "%08X", s.cur); break;
        default: snprintf(out, size, "%02X", s.aux); break;
    }
}

// The first key that differs, in key order, or -1.
int first_diff(const Signature& a, const Signature& b) {
    if (a.scene != b.scene) return 0;
    if (a.step != b.step) return 1;
    if (a.next != b.next) return 2;
    if (a.cur != b.cur) return 3;
    if (a.aux != b.aux) return 4;
    return -1;
}

int sig_json(const Signature& s, char* out, size_t size) {
    return snprintf(out, size,
                    "{\"scene\":\"%04X\",\"step\":\"%04X\",\"next\":\"%04X\",\"cur\":\"%08X\","
                    "\"aux\":\"%02X\"}",
                    s.scene, s.step, s.next, s.cur, s.aux);
}

// --- probes (versioned with sig_version) ----------------------------------------

struct Probe {
    const char* name;
    uint32_t addr;
    uint32_t len;
};

// v1. `mission_cursor` is the mission field's cursor object
// (app/src/mission_cursor.hpp). `army` is the army record at 0x80196A78, 0x94
// bytes: the name at +0x00 and the gold at +0x14 (0x80196A8C); see
// docs/notes-save-items.md, the descriptor table row "16 | 80196A78 | 0x94" and
// section 4 "Gold".
constexpr Probe kProbes[] = {
    {"mission_cursor", 0x800E91D0u, 0x1Cu},
    {"army", 0x80196A78u, 0x94u},
};
constexpr size_t kProbeCount = sizeof(kProbes) / sizeof(kProbes[0]);

uint32_t probe_hash(const uint8_t* base, const Probe& probe) {
    uint32_t hash = 2166136261u;
    for (uint32_t i = 0; i < probe.len; i++) {
        hash ^= guest_byte(base, probe.addr + i);
        hash *= 16777619u;
    }
    return hash;
}

std::string probe_json(const uint8_t* base) {
    std::string out = "{";
    for (size_t i = 0; i < kProbeCount; i++) {
        char item[96];
        snprintf(item, sizeof(item), "%s\"%s\":\"%08X\"", i == 0 ? "" : ",", kProbes[i].name,
                 base != nullptr ? probe_hash(base, kProbes[i]) : 0u);
        out += item;
    }
    out += "}";
    return out;
}

// --- display-list hash (headless build) ------------------------------------------
//
// The null renderer hashes every graphics task's display list (dl_hash.hpp). A
// recording made by the headless build stores the last task's hash once per
// signature run: on the poll with index kDlPollsAfter inside the run of polls
// that share one signature (index 0 is the poll that entered it). A run shorter
// than that gets no line. The replay compares at the same index of the same run.

//
// The value at one poll is not a fixed frame. The gfx thread hashes a task
// after the game submits it, so a poll can see the task before or after the
// last one, and the game advances some animations by retrace count, so two runs
// do not submit the same set of frames. L4 measurement on the title: 21 of 30
// replays saw the recorded task at the poll itself and the other 9 saw the task
// before it. The replay therefore accepts the recorded hash when any task hashed
// from kDlWindow polls before the position to kDlWindow polls after it carries
// it (30 of 30 title and 10 of 10 Load Game checks matched).

constexpr uint32_t kDlPollsAfter = 30;
constexpr uint32_t kDlWindow = 8;

// False when this build computes no hash (RT64) or no task has been hashed.
bool dl_sample(uint64_t& ucode, uint64_t& hash, uint64_t* tasks_out = nullptr) {
#if defined(OGRE_USE_RT64)
    (void)ucode;
    (void)hash;
    (void)tasks_out;
    return false;
#else
    uint64_t tasks = 0;
    const bool ok = ogre_dl_last(&ucode, &hash, &tasks) && tasks != 0;
    if (tasks_out != nullptr) {
        *tasks_out = tasks;
    }
    return ok;
#endif
}

// 1 found, 0 not found, -1 the window left the renderer's ring.
int dl_seen_since(uint64_t first_task, uint64_t ucode, uint64_t hash, uint64_t& tasks_seen) {
#if defined(OGRE_USE_RT64)
    (void)first_task;
    (void)ucode;
    (void)hash;
    tasks_seen = 0;
    return 0;
#else
    return ogre_dl_seen_since(first_task, ucode, hash, &tasks_seen);
#endif
}

// --- events and sinks ---------------------------------------------------------------

struct Event {
    enum Kind : uint8_t { Seg, Mark, Taint, Dl } kind = Seg;
    uint32_t seg = 0;       // global segment index
    Signature sig;
    uint16_t b = 0;
    float x = 0.0f;
    float y = 0.0f;
    uint32_t polls = 0;     // Seg: poll count; Mark: polls_in_seg
    int n = 0;              // Mark number
    std::string note;
    std::string shot;
    std::string probe;
    const char* reason = "";
    int only_sink = -1;     // Taint: one sink, or -1 for every open sink
    uint64_t dl_ucode = 0;  // Dl: the ucode key and the display-list hash
    uint64_t dl_hash = 0;
};

struct SinkState {
    FILE* file = nullptr;
    char raw_path[1024] = {};   // for the crash path's raw writes
    uint32_t seg_base = 0;      // global index of this sink's segment 0
    uint32_t segments = 0;      // seg lines written
    bool open = false;
};

// The queue lock. It records its owner, so the crash path can tell that the
// faulting thread already holds it (a try_lock by the owner is undefined).
class OwnedMutex {
public:
    void lock() {
        mu_.lock();
        owner_.store(std::this_thread::get_id(), std::memory_order_relaxed);
    }
    bool try_lock() {
        if (!mu_.try_lock()) {
            return false;
        }
        owner_.store(std::this_thread::get_id(), std::memory_order_relaxed);
        return true;
    }
    void unlock() {
        owner_.store(std::thread::id(), std::memory_order_relaxed);
        mu_.unlock();
    }
    bool owned_by_this_thread() const {
        return owner_.load(std::memory_order_relaxed) == std::this_thread::get_id();
    }

private:
    std::mutex mu_;
    std::atomic<std::thread::id> owner_{};
};

OwnedMutex g_mu;

// `[replay]` lines are formatted under g_mu into g_out and printed after g_mu is
// released, under g_out_mu, which is never taken while g_mu is held. A full
// stdout pipe then blocks only the printing thread, not the queue.
std::string g_out;
std::mutex g_out_mu;

// Polls inside `poll` right now. `finish` waits for them, so a poll in its
// unlocked live() call when the run ends is still recorded.
std::atomic<int> g_polls_in_flight{0};
SinkState g_sinks[kSinkCount];
std::vector<Event> g_queue;
std::vector<std::string> g_mods;

// Recorder state (game thread, under g_mu).
struct OpenSegment {
    bool valid = false;
    uint32_t index = 0;
    Signature sig;
    uint16_t b = 0;
    float x = 0.0f;
    float y = 0.0f;
    uint32_t polls = 0;
};
OpenSegment g_open;
uint32_t g_next_index = 0;
bool g_record_on = false;

// The run of polls that share one signature (for the dl line).
struct SignatureRun {
    bool valid = false;
    Signature sig;
    uint32_t seg = 0;    // global index of the segment that entered it
    uint32_t polls = 0;  // polls in the run so far
};
SignatureRun g_run;

struct PendingMark {
    int n;
    std::string note;
    std::string shot;
};
std::vector<PendingMark> g_pending_marks;
int g_next_mark = 1;

std::atomic<int> g_exit_code{-1};
std::atomic<bool> g_exit_mismatch{false};

bool same_input(uint16_t b1, float x1, float y1, uint16_t b2, float x2, float y2) {
    return b1 == b2 && memcmp(&x1, &x2, sizeof(float)) == 0 && memcmp(&y1, &y2, sizeof(float)) == 0;
}

int format_float(float value, char* out, size_t size) {
    return snprintf(out, size, "%.9g", static_cast<double>(value));
}

// One event as a line for one sink. Returns the length, or 0 when the event
// predates the sink (a segment closed before a mid-run tracking session).
int format_event(const Event& ev, const SinkState& sink, char* out, size_t size) {
    char sig[128];
    switch (ev.kind) {
        case Event::Seg: {
            if (ev.seg < sink.seg_base) {
                return 0;
            }
            sig_json(ev.sig, sig, sizeof(sig));
            char xs[32];
            char ys[32];
            format_float(ev.x, xs, sizeof(xs));
            format_float(ev.y, ys, sizeof(ys));
            return snprintf(out, size,
                            "{\"t\":\"seg\",\"i\":%u,\"sig\":%s,\"b\":\"%04X\",\"x\":%s,\"y\":%s,"
                            "\"polls\":%u}\n",
                            ev.seg - sink.seg_base, sig, ev.b, xs, ys, ev.polls);
        }
        case Event::Mark: {
            if (ev.seg < sink.seg_base) {
                return 0;
            }
            sig_json(ev.sig, sig, sizeof(sig));
            return snprintf(out, size,
                            "{\"t\":\"mark\",\"n\":%d,\"note\":\"%s\",\"seg\":%u,"
                            "\"polls_in_seg\":%u,\"sig\":%s,\"probe\":%s,\"shot\":\"%s\"}\n",
                            ev.n, ev.note.c_str(), ev.seg - sink.seg_base, ev.polls, sig,
                            ev.probe.c_str(), ev.shot.c_str());
        }
        case Event::Taint:
            if (ev.only_sink >= 0 && &sink != &g_sinks[ev.only_sink]) {
                return 0;
            }
            return snprintf(out, size, "{\"t\":\"taint\",\"reason\":\"%s\"}\n", ev.reason);
        case Event::Dl:
            if (ev.seg < sink.seg_base) {
                return 0;
            }
            return snprintf(out, size,
                            "{\"t\":\"dl\",\"seg\":%u,\"polls_after\":%u,\"ucode\":\"%016llX\","
                            "\"hash\":\"%016llX\"}\n",
                            ev.seg - sink.seg_base, ev.polls,
                            static_cast<unsigned long long>(ev.dl_ucode),
                            static_cast<unsigned long long>(ev.dl_hash));
    }
    return 0;
}

// Clamped so a too-long line is cut, never overrun.
int clamp_len(int n, size_t size) {
    if (n < 0) return 0;
    if (static_cast<size_t>(n) >= size) return static_cast<int>(size - 1);
    return n;
}

void write_events(const std::vector<Event>& events) {
    char line[8192];
    for (const Event& ev : events) {
        for (SinkState& sink : g_sinks) {
            if (!sink.open || sink.file == nullptr) {
                continue;
            }
            const int n = clamp_len(format_event(ev, sink, line, sizeof(line)), sizeof(line));
            if (n > 0) {
                fwrite(line, 1, static_cast<size_t>(n), sink.file);
                if (ev.kind == Event::Seg) {
                    sink.segments++;
                }
            }
        }
    }
    for (SinkState& sink : g_sinks) {
        if (sink.open && sink.file != nullptr) {
            fflush(sink.file);
        }
    }
}

Event segment_event(const OpenSegment& open) {
    Event ev;
    ev.kind = Event::Seg;
    ev.seg = open.index;
    ev.sig = open.sig;
    ev.b = open.b;
    ev.x = open.x;
    ev.y = open.y;
    ev.polls = open.polls;
    return ev;
}

void update_active_bits(uint32_t set, uint32_t clear) {
    uint32_t value = g_active.load(std::memory_order_relaxed);
    g_active.store((value | set) & ~clear, std::memory_order_relaxed);
}

// --- recorder (game thread, g_mu held) ----------------------------------------------

// Queues the pending bookmarks at (open segment, `polls_before`).
void emit_pending_marks(const Signature& sig, uint32_t polls_before, const uint8_t* base) {
    if (g_pending_marks.empty()) {
        return;
    }
    const std::string probe = probe_json(base);
    for (PendingMark& mark : g_pending_marks) {
        Event ev;
        ev.kind = Event::Mark;
        ev.n = mark.n;
        ev.note = std::move(mark.note);
        ev.shot = std::move(mark.shot);
        ev.seg = g_open.index;
        ev.polls = polls_before;
        ev.sig = sig;
        ev.probe = probe;
        g_queue.push_back(std::move(ev));
    }
    g_pending_marks.clear();
}

void record_poll(const Signature& sig, uint16_t b, float x, float y, const uint8_t* base) {
    uint32_t polls_before = 0;
    if (g_open.valid && g_open.sig == sig && same_input(g_open.b, g_open.x, g_open.y, b, x, y)) {
        polls_before = g_open.polls;
        g_open.polls++;
    } else {
        if (g_open.valid) {
            g_queue.push_back(segment_event(g_open));
        }
        g_open.valid = true;
        g_open.index = g_next_index++;
        g_open.sig = sig;
        g_open.b = b;
        g_open.x = x;
        g_open.y = y;
        g_open.polls = 1;
    }
    emit_pending_marks(sig, polls_before, base);

    if (!g_run.valid || g_run.sig != sig) {
        g_run.valid = true;
        g_run.sig = sig;
        g_run.seg = g_open.index;
        g_run.polls = 0;
    }
    const uint32_t run_index = g_run.polls++;
    uint64_t ucode = 0;
    uint64_t hash = 0;
    if (run_index == kDlPollsAfter && dl_sample(ucode, hash)) {
        Event ev;
        ev.kind = Event::Dl;
        ev.seg = g_run.seg;
        ev.polls = kDlPollsAfter;
        ev.dl_ucode = ucode;
        ev.dl_hash = hash;
        g_queue.push_back(std::move(ev));
    }
}

// --- replay player (game thread, g_mu held) -----------------------------------------

struct ReplaySegment {
    Signature sig;
    uint16_t b = 0;
    float x = 0.0f;
    float y = 0.0f;
    uint32_t polls = 0;
};

struct ReplayMark {
    int n = 0;
    uint32_t seg = 0;
    uint32_t polls_in_seg = 0;
    std::vector<std::pair<std::string, std::string>> probes;
    bool checked = false;
};

struct ReplayDl {
    uint32_t seg = 0;
    uint32_t polls_after = 0;
    std::string ucode;  // 16 hex digits, as recorded
    std::string hash;
};

struct Replay {
    std::vector<ReplaySegment> segs;
    std::vector<ReplayMark> marks;
    std::vector<ReplayDl> dls;
    std::string path;
    bool started = false;
    bool done = false;
    bool dl_strict = false;  // OGRE_REPLAY_DL=strict: a dl difference is a mismatch
    uint32_t i = 0;
    uint64_t held = 0;
    uint32_t run_seg = 0;     // the segment that entered the current signature run
    uint64_t run_polls = 0;   // polls applied in that run
    // The display-list check in progress (an index into dls, or -1).
    int dl_open = -1;
    uint64_t dl_first_task = 0;   // first task number of its window
    bool dl_live_valid = false;   // the sample at the recorded position
    uint64_t dl_live_ucode = 0;
    uint64_t dl_live_hash = 0;
    bool dl_failed = false;       // a strict check failed; the poll reports it
    std::string dl_fail_expected;
    std::string dl_fail_live;
    uint64_t pre_wait = 0;
    uint64_t applied = 0;
    uint64_t wait_bound = 1800;
    bool exit_on_end = false;
};
Replay g_replay;
bool g_replay_on = false;

// Queues one stdout line (g_mu held); flush_out prints it.
void print_line(const char* text) {
    g_out += text;
}

// Prints the queued lines. Called without g_mu held.
// g_out_mu is taken first, so two callers print in the order they took the text;
// g_mu is never held while g_out_mu is being acquired.
void flush_out() {
    std::lock_guard<std::mutex> out_lock(g_out_mu);
    std::string text;
    {
        std::lock_guard<OwnedMutex> lock(g_mu);
        text.swap(g_out);
    }
    if (text.empty()) {
        return;
    }
    fputs(text.c_str(), stdout);
    fflush(stdout);
}

void replay_progress() {
    char line[96];
    snprintf(line, sizeof(line), "[replay] progress seg=%u/%zu\n", g_replay.i, g_replay.segs.size());
    print_line(line);
}

// Ends the open display-list check: prints match or differ, and with
// OGRE_REPLAY_DL=strict marks a difference for the poll to report.
void dl_check_close() {
    Replay& r = g_replay;
    if (r.dl_open < 0) {
        return;
    }
    const ReplayDl& dl = r.dls[static_cast<size_t>(r.dl_open)];
    r.dl_open = -1;
    const uint64_t want_ucode = strtoull(dl.ucode.c_str(), nullptr, 16);
    const uint64_t want_hash = strtoull(dl.hash.c_str(), nullptr, 16);
    uint64_t seen = 0;
    const int found = dl_seen_since(r.dl_first_task, want_ucode, want_hash, seen);
    if (!r.dl_live_valid) {
        uint64_t tasks = 0;
        r.dl_live_valid = dl_sample(r.dl_live_ucode, r.dl_live_hash, &tasks);
    }
    char want[40];
    char got[40];
    snprintf(want, sizeof(want), "%s:%s", dl.ucode.c_str(), dl.hash.c_str());
    snprintf(got, sizeof(got), "%016llX:%016llX", static_cast<unsigned long long>(r.dl_live_ucode),
             static_cast<unsigned long long>(r.dl_live_hash));
    char line[256];
    snprintf(line, sizeof(line), "[replay] dl seg=%u %s expected=%s live=%s window=%llu%s\n", dl.seg,
             found == 1 ? "match" : "differ", want, got, static_cast<unsigned long long>(seen),
             found < 0 ? " (window left the ring)" : "");
    print_line(line);
    if (found != 1 && r.dl_strict && !r.dl_failed) {
        r.dl_failed = true;
        r.dl_fail_expected = want;
        r.dl_fail_live = got;
    }
}

// Opens, samples and closes the display-list checks at this run position.
// `run_index` is the index of the poll being applied inside the signature run.
void dl_check_poll(uint64_t run_index) {
    Replay& r = g_replay;
    for (size_t k = 0; k < r.dls.size(); k++) {
        const ReplayDl& dl = r.dls[k];
        const uint32_t before = dl.polls_after < kDlWindow ? dl.polls_after : kDlWindow;
        if (dl.seg != r.run_seg || run_index != dl.polls_after - before) {
            continue;
        }
        dl_check_close();
        uint64_t ucode = 0;
        uint64_t hash = 0;
        uint64_t tasks = 0;
#if defined(OGRE_USE_RT64)
        char line[160];
        snprintf(line, sizeof(line), "[replay] dl seg=%u skipped (renderer %s computes no hash)\n",
                 dl.seg, renderer_name());
        print_line(line);
        continue;
#endif
        // Before the first task, `tasks` is 0 and the window starts at task 1.
        dl_sample(ucode, hash, &tasks);
        r.dl_open = static_cast<int>(k);
        r.dl_first_task = tasks;  // the last task hashed now is in the window
        r.dl_live_valid = false;
    }
    if (r.dl_open < 0) {
        return;
    }
    const ReplayDl& dl = r.dls[static_cast<size_t>(r.dl_open)];
    if (run_index == dl.polls_after) {
        uint64_t tasks = 0;
        r.dl_live_valid = dl_sample(r.dl_live_ucode, r.dl_live_hash, &tasks);
    }
    if (run_index >= static_cast<uint64_t>(dl.polls_after) + kDlWindow) {
        dl_check_close();
    }
}

void replay_advance(uint32_t to) {
    // A segment whose signature differs from the one before it starts a new
    // signature run, as in the recorder. A check still open closes with the
    // window it has.
    if (to == 0 || g_replay.segs[to].sig != g_replay.segs[to - 1].sig) {
        dl_check_close();
        g_replay.run_seg = to;
        g_replay.run_polls = 0;
    }
    g_replay.i = to;
    g_replay.held = 0;
    replay_progress();
}

// The replay has ended (ok or mismatch). With OGRE_REPLAY_EXIT=1 the player
// keeps an idle pad until the main thread ends the process; otherwise input
// returns to the live sources.
void replay_end(bool mismatch) {
    g_replay.done = true;
    if (g_replay.exit_on_end) {
        g_exit_mismatch.store(mismatch, std::memory_order_relaxed);
        g_exit_code.store(mismatch ? 3 : 0, std::memory_order_release);
    } else {
        g_replay_on = false;
        update_active_bits(0, kActiveReplay);
    }
}

void replay_ok() {
    char line[128];
    snprintf(line, sizeof(line), "[replay] ok segments=%zu polls=%llu\n", g_replay.segs.size(),
             static_cast<unsigned long long>(g_replay.applied));
    print_line(line);
    replay_end(false);
}

void replay_mismatch(const char* kind, const char* key, const char* expected, const char* live,
                     uint32_t polls) {
    char line[512];
    snprintf(line, sizeof(line),
             "[replay] MISMATCH seg=%u kind=%s key=%s expected=%s live=%s held=%llu polls=%u\n",
             g_replay.i, kind, key, expected, live, static_cast<unsigned long long>(g_replay.held),
             polls);
    print_line(line);
    replay_end(true);
}

// With OGRE_REPLAY_DL=strict, a failed display-list check is a mismatch
// (kind=dl). Returns true when it ended the replay.
bool dl_report_failure(uint32_t polls) {
    if (!g_replay.dl_failed || g_replay.done) {
        return false;
    }
    replay_mismatch("dl", "hash", g_replay.dl_fail_expected.c_str(), g_replay.dl_fail_live.c_str(),
                    polls);
    return true;
}

void replay_sig_mismatch(const char* kind, const Signature& expected, const Signature& live,
                         uint32_t polls) {
    int key = first_diff(expected, live);
    if (key < 0) {
        key = 0;
    }
    char want[16];
    char got[16];
    key_text(expected, key, want, sizeof(want));
    key_text(live, key, got, sizeof(got));
    replay_mismatch(kind, kKeyNames[key], want, got, polls);
}

void apply_idle(uint16_t* buttons, float* x, float* y) {
    *buttons = 0;
    *x = 0.0f;
    *y = 0.0f;
}

// Checks one recorded bookmark now: prints `[replay] mark` and compares its
// probes. Returns true when a probe differs (the replay has then ended).
bool check_mark(ReplayMark& mark, const uint8_t* base, uint32_t polls) {
    Replay& r = g_replay;
    mark.checked = true;
    char line[96];
    snprintf(line, sizeof(line), "[replay] mark n=%d seg=%u\n", mark.n, r.i);
    print_line(line);
    for (const auto& probe : mark.probes) {
        for (const Probe& known : kProbes) {
            if (probe.first != known.name) {
                continue;
            }
            char live_hash[16];
            snprintf(live_hash, sizeof(live_hash), "%08X",
                     base != nullptr ? probe_hash(base, known) : 0u);
            if (probe.second != live_hash) {
                replay_mismatch("probe", known.name, probe.second.c_str(), live_hash, polls);
                return true;
            }
        }
    }
    return false;
}

// The player is leaving segments [from, to) (an advance, a skip-ahead or the
// end): every bookmark of those segments that step 4 has not checked is
// checked now, with `held` = the polls applied in the segment being left.
// This is where a bookmark at polls_in_seg == polls applied is checked.
bool check_marks_leaving(uint32_t from, uint32_t to, const uint8_t* base) {
    Replay& r = g_replay;
    for (ReplayMark& mark : r.marks) {
        if (!mark.checked && mark.seg >= from && mark.seg < to) {
            if (check_mark(mark, base, r.segs[r.i].polls)) {
                return true;
            }
        }
    }
    return false;
}

// The replay rule of the spec. Returns false when the player is off and the
// poll should use the live sources.
bool replay_poll(const Signature& live, const uint8_t* base, uint16_t* buttons, float* x,
                 float* y) {
    Replay& r = g_replay;
    if (r.done) {
        apply_idle(buttons, x, y);
        return true;
    }
    const uint32_t count = static_cast<uint32_t>(r.segs.size());
    if (!r.started) {
        if (count == 0) {
            replay_ok();
            apply_idle(buttons, x, y);
            return true;
        }
        if (live != r.segs[0].sig) {
            r.pre_wait++;
            if (r.pre_wait > r.wait_bound) {
                r.held = r.pre_wait;
                replay_sig_mismatch("timeout", r.segs[0].sig, live, 0);
            }
            apply_idle(buttons, x, y);
            return true;
        }
        r.started = true;
        replay_advance(0);
    }

    // 1. Advance as far as the rules allow.
    for (;;) {
        if (r.i + 1 >= count) {
            if (r.held >= r.segs[r.i].polls) {
                if (check_marks_leaving(r.i, count, base)) {
                    apply_idle(buttons, x, y);
                    return true;
                }
                dl_check_close();
                if (!dl_report_failure(r.segs[r.i].polls)) {
                    replay_ok();
                }
                apply_idle(buttons, x, y);
                return true;
            }
            break;
        }
        const ReplaySegment& cur = r.segs[r.i];
        const ReplaySegment& next = r.segs[r.i + 1];
        if (next.sig == cur.sig) {
            // Counted: an input change inside one state.
            if (r.held >= cur.polls) {
                if (check_marks_leaving(r.i, r.i + 1, base)) {
                    apply_idle(buttons, x, y);
                    return true;
                }
                replay_advance(r.i + 1);
                continue;
            }
            break;
        }
        // Waiting: the next segment starts when the game reaches its state.
        if (live == next.sig) {
            if (check_marks_leaving(r.i, r.i + 1, base)) {
                apply_idle(buttons, x, y);
                return true;
            }
            replay_advance(r.i + 1);
            continue;
        }
        // Skip-ahead over transient states this run did not show.
        bool skipped = false;
        for (uint32_t j = r.i + 2; j <= r.i + 8 && j < count; j++) {
            if (live != r.segs[j].sig) {
                continue;
            }
            bool passive = true;
            for (uint32_t k = r.i + 1; k < j; k++) {
                if (!same_input(r.segs[k].b, r.segs[k].x, r.segs[k].y, cur.b, cur.x, cur.y)) {
                    passive = false;
                    break;
                }
            }
            if (passive) {
                if (check_marks_leaving(r.i, j, base)) {
                    apply_idle(buttons, x, y);
                    return true;
                }
                replay_advance(j);
                skipped = true;
                break;
            }
        }
        if (skipped) {
            continue;
        }
        break;
    }

    // A strict display-list check that a run change closed.
    if (dl_report_failure(r.segs[r.i].polls)) {
        apply_idle(buttons, x, y);
        return true;
    }

    // 2. Check the live state against the mode.
    const ReplaySegment& seg = r.segs[r.i];
    const bool counted = (r.i + 1 >= count) || (r.segs[r.i + 1].sig == seg.sig);
    if (counted) {
        if (live != seg.sig) {
            replay_sig_mismatch("sig", seg.sig, live, seg.polls);
            apply_idle(buttons, x, y);
            return true;
        }
    } else if (r.held > static_cast<uint64_t>(seg.polls) + r.wait_bound) {
        replay_sig_mismatch("timeout", r.segs[r.i + 1].sig, live, seg.polls);
        apply_idle(buttons, x, y);
        return true;
    }

    // 3. Apply the segment.
    *buttons = seg.b;
    *x = seg.x;
    *y = seg.y;
    const uint64_t held_before = r.held;
    r.held++;
    r.applied++;
    const uint64_t run_index = r.run_polls++;

    // A recorded display-list hash around this run position: its window.
    dl_check_poll(run_index);
    if (dl_report_failure(seg.polls)) {
        return true;
    }

    // 4. A recorded bookmark at this position: compare its probes.
    for (ReplayMark& mark : r.marks) {
        if (mark.checked || mark.seg != r.i || mark.polls_in_seg != held_before) {
            continue;
        }
        // A mismatch reports the position the mark names.
        r.held = held_before;
        if (check_mark(mark, base, seg.polls)) {
            return true;
        }
        r.held = held_before + 1;
    }
    return true;
}

// --- a small JSON reader for the recording's own lines -------------------------------

struct JValue {
    enum Type { Null, Bool, Number, String, Object, Array } type = Null;
    bool boolean = false;
    double number = 0.0;
    std::string text;
    std::vector<std::pair<std::string, JValue>> members;
    std::vector<JValue> items;

    const JValue* get(const char* key) const {
        for (const auto& member : members) {
            if (member.first == key) {
                return &member.second;
            }
        }
        return nullptr;
    }
};

struct JParser {
    const char* p;
    const char* end;
    bool ok = true;

    void ws() {
        while (p < end && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) p++;
    }
    bool lit(const char* word) {
        const size_t n = strlen(word);
        if (static_cast<size_t>(end - p) >= n && memcmp(p, word, n) == 0) {
            p += n;
            return true;
        }
        return false;
    }
    void put_utf8(std::string& out, uint32_t cp) {
        if (cp < 0x80) {
            out += static_cast<char>(cp);
        } else if (cp < 0x800) {
            out += static_cast<char>(0xC0 | (cp >> 6));
            out += static_cast<char>(0x80 | (cp & 0x3F));
        } else {
            out += static_cast<char>(0xE0 | (cp >> 12));
            out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
            out += static_cast<char>(0x80 | (cp & 0x3F));
        }
    }
    std::string str() {
        std::string out;
        p++;  // opening quote
        while (p < end && *p != '"') {
            if (*p == '\\' && p + 1 < end) {
                p++;
                switch (*p) {
                    case 'n': out += '\n'; break;
                    case 't': out += '\t'; break;
                    case 'r': out += '\r'; break;
                    case 'b': out += '\b'; break;
                    case 'f': out += '\f'; break;
                    case 'u': {
                        if (end - p < 5) {
                            ok = false;
                            return out;
                        }
                        char hex[5] = {p[1], p[2], p[3], p[4], 0};
                        put_utf8(out, static_cast<uint32_t>(strtoul(hex, nullptr, 16)));
                        p += 4;
                        break;
                    }
                    default: out += *p; break;
                }
                p++;
            } else {
                out += *p++;
            }
        }
        if (p >= end) {
            ok = false;
            return out;
        }
        p++;  // closing quote
        return out;
    }
    JValue value(int depth) {
        JValue v;
        ws();
        if (p >= end || depth > 16) {
            ok = false;
            return v;
        }
        if (*p == '{') {
            v.type = JValue::Object;
            p++;
            ws();
            if (p < end && *p == '}') {
                p++;
                return v;
            }
            while (ok) {
                ws();
                if (p >= end || *p != '"') {
                    ok = false;
                    break;
                }
                std::string key = str();
                ws();
                if (p >= end || *p != ':') {
                    ok = false;
                    break;
                }
                p++;
                JValue member = value(depth + 1);
                v.members.emplace_back(std::move(key), std::move(member));
                ws();
                if (p < end && *p == ',') {
                    p++;
                    continue;
                }
                if (p < end && *p == '}') {
                    p++;
                    break;
                }
                ok = false;
            }
            return v;
        }
        if (*p == '[') {
            v.type = JValue::Array;
            p++;
            ws();
            if (p < end && *p == ']') {
                p++;
                return v;
            }
            while (ok) {
                v.items.push_back(value(depth + 1));
                ws();
                if (p < end && *p == ',') {
                    p++;
                    continue;
                }
                if (p < end && *p == ']') {
                    p++;
                    break;
                }
                ok = false;
            }
            return v;
        }
        if (*p == '"') {
            v.type = JValue::String;
            v.text = str();
            return v;
        }
        if (lit("true")) {
            v.type = JValue::Bool;
            v.boolean = true;
            return v;
        }
        if (lit("false")) {
            v.type = JValue::Bool;
            return v;
        }
        if (lit("null")) {
            return v;
        }
        // A number: copy it out so strtod cannot read past the line.
        char buffer[64];
        size_t n = 0;
        while (p < end && n + 1 < sizeof(buffer) &&
               (strchr("+-0123456789.eE", *p) != nullptr)) {
            buffer[n++] = *p++;
        }
        buffer[n] = '\0';
        char* stop = nullptr;
        v.number = strtod(buffer, &stop);
        if (n == 0 || stop != buffer + n) {
            ok = false;
        }
        v.type = JValue::Number;
        return v;
    }
};

bool parse_hex(const JValue* value, uint32_t& out) {
    if (value == nullptr || value->type != JValue::String || value->text.empty()) {
        return false;
    }
    char* stop = nullptr;
    const unsigned long parsed = strtoul(value->text.c_str(), &stop, 16);
    if (*stop != '\0') {
        return false;
    }
    out = static_cast<uint32_t>(parsed);
    return true;
}

bool parse_sig(const JValue* value, Signature& out) {
    if (value == nullptr || value->type != JValue::Object) {
        return false;
    }
    uint32_t scene = 0, step = 0, next = 0, cur = 0, aux = 0;
    if (!parse_hex(value->get("scene"), scene) || !parse_hex(value->get("step"), step) ||
        !parse_hex(value->get("next"), next) || !parse_hex(value->get("cur"), cur) ||
        !parse_hex(value->get("aux"), aux)) {
        return false;
    }
    out.scene = static_cast<uint16_t>(scene);
    out.step = static_cast<uint16_t>(step);
    out.next = static_cast<uint16_t>(next);
    out.cur = cur;
    out.aux = static_cast<uint8_t>(aux);
    return true;
}

double number_or(const JValue* value, double fallback) {
    return (value != nullptr && value->type == JValue::Number) ? value->number : fallback;
}

std::string string_or(const JValue* value, const char* fallback) {
    return (value != nullptr && value->type == JValue::String) ? value->text : fallback;
}

std::string hex64(uint64_t value) {
    char text[32];
    snprintf(text, sizeof(text), "%016llX", static_cast<unsigned long long>(value));
    return text;
}

bool env_truthy(const char* name) {
    const char* value = getenv(name);
    if (value == nullptr || value[0] == '\0') {
        return false;
    }
    return strcmp(value, "0") != 0 && strcmp(value, "off") != 0 && strcmp(value, "false") != 0 &&
           strcmp(value, "no") != 0;
}

// FNV-1a 64 of a file, or empty when it cannot be read.
std::string file_fnv64(const char* path) {
    FILE* file = fopen(path, "rb");
    if (file == nullptr) {
        return {};
    }
    uint64_t hash = 14695981039346656037ull;
    uint8_t buffer[65536];
    size_t got = 0;
    while ((got = fread(buffer, 1, sizeof(buffer), file)) > 0) {
        for (size_t i = 0; i < got; i++) {
            hash ^= buffer[i];
            hash *= 1099511628211ull;
        }
    }
    fclose(file);
    return hex64(hash);
}

std::map<std::string, std::string> ogre_environment() {
    std::map<std::string, std::string> out;
#if defined(_WIN32)
    char** env = _environ;
#else
    char** env = environ;
#endif
    if (env == nullptr) {
        return out;
    }
    for (char** entry = env; *entry != nullptr; entry++) {
        const char* text = *entry;
        if (strncmp(text, "OGRE_", 5) != 0) {
            continue;
        }
        const char* equals = strchr(text, '=');
        if (equals == nullptr) {
            continue;
        }
        out[std::string(text, equals)] = equals + 1;
    }
    return out;
}

std::string header_line(const char* source, bool replayable) {
    const char* save = getenv("OGRE_SAVE");
    const std::string save_path = (save != nullptr) ? save : "";
    const std::string save_hash = save_path.empty() ? std::string() : file_fnv64(save_path.c_str());
    const char* commit = getenv("OGRE_TEST_COMMIT");
    std::string line = "{\"t\":\"header\",\"format\":" + std::to_string(kFormat) +
                       ",\"sig_version\":" + std::to_string(kSigVersion) + ",\"rom\":\"" +
                       rom_hash_text() + "\",\"commit\":\"" +
                       json_escape((commit != nullptr && commit[0] != '\0') ? commit : "unknown") +
                       "\",\"save\":\"" + json_escape(save_path) + "\",\"save_fnv64\":\"" +
                       save_hash + "\",\"speed\":" + std::to_string(ogre::game_speed()) +
                       ",\"audio\":\"" + audio_name() + "\",\"renderer\":\"" + renderer_name() +
                       "\",\"env\":{";
    bool first = true;
    for (const auto& entry : ogre_environment()) {
        line += (first ? "\"" : ",\"") + json_escape(entry.first) + "\":\"" +
                json_escape(entry.second) + "\"";
        first = false;
    }
    line += "},\"mods\":[";
    for (size_t i = 0; i < g_mods.size(); i++) {
        line += (i == 0 ? "\"" : ",\"") + json_escape(g_mods[i]) + "\"";
    }
    line += std::string("],\"replayable\":") + (replayable ? "true" : "false") + ",\"source\":\"" +
            source + "\"}\n";
    return line;
}

}  // namespace

// --- public ------------------------------------------------------------------------------

std::string json_escape(const std::string& text) {
    std::string out;
    out.reserve(text.size() + 8);
    for (const char c : text) {
        const unsigned char u = static_cast<unsigned char>(c);
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (u < 0x20) {
                    char escaped[8];
                    snprintf(escaped, sizeof(escaped), "\\u%04x", u);
                    out += escaped;
                } else {
                    out += c;
                }
        }
    }
    return out;
}

const char* renderer_name() {
#if defined(OGRE_USE_RT64)
    return "rt64";
#else
    return "null";
#endif
}

const char* audio_name() {
    // sdl_platform.cpp skips the output device whenever the variable is set.
    return getenv("OGRE_NO_AUDIO") != nullptr ? "none" : "on";
}

std::string rom_hash_text() {
    return hex64(ogre::ROM_HASH);
}

void set_mods(const std::vector<std::string>& mods) {
    g_mods = mods;
}

bool poll(int controller, uint16_t* buttons, float* x, float* y, LiveInput live) {
    g_polls_in_flight.fetch_add(1, std::memory_order_acq_rel);
    const uint8_t* base = ultramodern_get_rdram_base();
    // The signature is sampled at the top of the poll, before the input.
    const Signature sig = read_signature(base);
    bool connected = true;
    {
        std::unique_lock<OwnedMutex> lock(g_mu);
        bool replayed = false;
        bool record = true;
        if (g_replay_on) {
            const uint64_t applied_before = g_replay.applied;
            replayed = replay_poll(sig, base, buttons, x, y);
            // With OGRE_REPLAY_EXIT=1, the idle polls from the end of the replay
            // to the process exit are not part of the run: the replay's own
            // recording stops at the last poll that applied a segment, so its
            // polls add up to the player's.
            if (g_replay.done && g_replay.exit_on_end && g_replay.applied == applied_before) {
                record = false;
            }
        }
        if (!replayed) {
            lock.unlock();
            connected = live(controller, buttons, x, y);
            lock.lock();
            if (!connected) {
                apply_idle(buttons, x, y);
            }
        }
        if (g_record_on && record) {
            record_poll(sig, *buttons, *x, *y, base);
        }
    }
    g_polls_in_flight.fetch_sub(1, std::memory_order_acq_rel);
    flush_out();
    return connected;
}

bool start_recording(Sink sink, const std::string& path, const char* source, bool replayable,
                     std::string& error) {
    FILE* file = fopen(path.c_str(), "wb");
    if (file == nullptr) {
        error = "could not open " + path + " for writing";
        return false;
    }
    const std::string header = header_line(source, replayable);
    fwrite(header.data(), 1, header.size(), file);
    fflush(file);
    std::lock_guard<OwnedMutex> lock(g_mu);
    SinkState& state = g_sinks[sink];
    if (state.file != nullptr) {
        fclose(state.file);
    }
    state = SinkState{};
    state.file = file;
    const size_t length = path.size() < sizeof(state.raw_path) - 1 ? path.size()
                                                                   : sizeof(state.raw_path) - 1;
    memcpy(state.raw_path, path.data(), length);
    state.raw_path[length] = '\0';
    // A sink opened mid-run starts at the segment that is open now.
    state.seg_base = g_open.valid ? g_open.index : g_next_index;
    state.open = true;
    g_record_on = true;
    update_active_bits(kActiveRecord, 0);
    return true;
}

void stop_sink(Sink sink, const char* reason, int code) {
    // A poll that is inside its unlocked live() call is recorded first. The
    // wait is bounded by a count, because this file reads no clock; a poll
    // takes microseconds.
    for (int spin = 0; spin < 1000000 && g_polls_in_flight.load(std::memory_order_acquire) > 0;
         spin++) {
        std::this_thread::yield();
    }
    std::vector<Event> events;
    {
        std::lock_guard<OwnedMutex> lock(g_mu);
        SinkState& state = g_sinks[sink];
        if (!state.open) {
            return;
        }
        // A bookmark the game thread has not reached yet (no poll since the
        // command) is placed at the last recorded poll of the open segment, so a
        // replay reaches it; its probes are read now.
        if (g_open.valid) {
            emit_pending_marks(g_open.sig, g_open.polls > 0 ? g_open.polls - 1 : 0,
                               ultramodern_get_rdram_base());
        }
        events.swap(g_queue);
        if (g_open.valid) {
            events.push_back(segment_event(g_open));
        }
        // The open segment is written into this sink now; the other sink, if
        // any, keeps it open, so the queue is written to every sink but the
        // open segment only to this one.
        write_events(std::vector<Event>(events.begin(),
                                        events.end() - (g_open.valid ? 1 : 0)));
        if (g_open.valid) {
            char line[1024];
            const int n = clamp_len(format_event(events.back(), state, line, sizeof(line)),
                                    sizeof(line));
            if (n > 0) {
                fwrite(line, 1, static_cast<size_t>(n), state.file);
                state.segments++;
            }
        }
        fprintf(state.file, "{\"t\":\"end\",\"reason\":\"%s\",\"code\":%d,\"segments\":%u}\n",
                reason, code, state.segments);
        fclose(state.file);
        state.file = nullptr;
        state.open = false;
        bool any = false;
        for (const SinkState& other : g_sinks) {
            any = any || other.open;
        }
        if (!any) {
            g_record_on = false;
            g_open.valid = false;
            g_run.valid = false;
            update_active_bits(0, kActiveRecord);
        }
    }
}

bool sink_open(Sink sink) {
    std::lock_guard<OwnedMutex> lock(g_mu);
    return g_sinks[sink].open;
}

bool recording() {
    std::lock_guard<OwnedMutex> lock(g_mu);
    return g_record_on;
}

bool start_replay(const std::string& path, std::string& error) {
    FILE* file = fopen(path.c_str(), "rb");
    if (file == nullptr) {
        error = "could not open " + path;
        return false;
    }
    std::string text;
    char buffer[65536];
    size_t got = 0;
    while ((got = fread(buffer, 1, sizeof(buffer), file)) > 0) {
        text.append(buffer, got);
    }
    fclose(file);

    Replay replay;
    replay.path = path;
    std::string header_speed;
    std::string header_renderer;
    std::string header_audio;
    bool have_header = false;
    size_t pos = 0;
    int line_number = 0;
    while (pos < text.size()) {
        size_t nl = text.find('\n', pos);
        if (nl == std::string::npos) {
            nl = text.size();
        }
        line_number++;
        const char* begin = text.data() + pos;
        const char* stop = text.data() + nl;
        pos = nl + 1;
        JParser parser{begin, stop};
        parser.ws();
        if (parser.p >= stop) {
            continue;  // blank line
        }
        JValue line = parser.value(0);
        if (!parser.ok || line.type != JValue::Object) {
            error = "line " + std::to_string(line_number) + " is not a JSON object";
            return false;
        }
        const std::string type = string_or(line.get("t"), "");
        if (type == "header") {
            have_header = true;
            if (number_or(line.get("sig_version"), 0) != kSigVersion) {
                error = "sig_version " + std::to_string(number_or(line.get("sig_version"), 0)) +
                        " is not " + std::to_string(kSigVersion);
                return false;
            }
            const JValue* speed = line.get("speed");
            if (speed != nullptr && speed->type == JValue::Number) {
                char speed_text[32];
                snprintf(speed_text, sizeof(speed_text), "%g", speed->number);
                header_speed = speed_text;
            }
            header_renderer = string_or(line.get("renderer"), "");
            header_audio = string_or(line.get("audio"), "");
        } else if (type == "seg") {
            ReplaySegment seg;
            uint32_t b = 0;
            if (!parse_sig(line.get("sig"), seg.sig) || !parse_hex(line.get("b"), b)) {
                error = "line " + std::to_string(line_number) + ": bad seg";
                return false;
            }
            const double index = number_or(line.get("i"), -1);
            if (index != static_cast<double>(replay.segs.size())) {
                error = "line " + std::to_string(line_number) + ": seg i is not " +
                        std::to_string(replay.segs.size());
                return false;
            }
            seg.b = static_cast<uint16_t>(b);
            seg.x = static_cast<float>(number_or(line.get("x"), 0));
            seg.y = static_cast<float>(number_or(line.get("y"), 0));
            seg.polls = static_cast<uint32_t>(number_or(line.get("polls"), 0));
            replay.segs.push_back(seg);
        } else if (type == "mark") {
            ReplayMark mark;
            mark.n = static_cast<int>(number_or(line.get("n"), 0));
            mark.seg = static_cast<uint32_t>(number_or(line.get("seg"), 0));
            mark.polls_in_seg = static_cast<uint32_t>(number_or(line.get("polls_in_seg"), 0));
            if (const JValue* probes = line.get("probe");
                probes != nullptr && probes->type == JValue::Object) {
                for (const auto& probe : probes->members) {
                    if (probe.second.type == JValue::String) {
                        mark.probes.emplace_back(probe.first, probe.second.text);
                    }
                }
            }
            replay.marks.push_back(std::move(mark));
        } else if (type == "dl") {
            ReplayDl dl;
            dl.seg = static_cast<uint32_t>(number_or(line.get("seg"), 0));
            dl.polls_after = static_cast<uint32_t>(number_or(line.get("polls_after"), 0));
            dl.ucode = string_or(line.get("ucode"), "");
            dl.hash = string_or(line.get("hash"), "");
            for (std::string* text : {&dl.ucode, &dl.hash}) {
                for (char& c : *text) {
                    if (c >= 'a' && c <= 'f') c = static_cast<char>(c - 'a' + 'A');
                }
            }
            replay.dls.push_back(std::move(dl));
        }
        // taint and end lines carry nothing the player needs.
    }
    if (!have_header) {
        error = "no header line";
        return false;
    }
    if (const char* bound = getenv("OGRE_REPLAY_WAIT_POLLS"); bound != nullptr && bound[0] != '\0') {
        replay.wait_bound = strtoull(bound, nullptr, 10);
    }
    replay.exit_on_end = env_truthy("OGRE_REPLAY_EXIT");
    if (const char* dl = getenv("OGRE_REPLAY_DL"); dl != nullptr && strcmp(dl, "strict") == 0) {
        replay.dl_strict = true;
    }

    char line[1200];
    snprintf(line, sizeof(line), "[replay] start segments=%zu file=%s\n", replay.segs.size(),
             path.c_str());
    {
        std::lock_guard<OwnedMutex> lock(g_mu);
        print_line(line);
        // Header checks: a difference is measured, not refused.
        const std::string live_speed = std::to_string(ogre::game_speed());
        if (!header_speed.empty() && header_speed != live_speed) {
            snprintf(line, sizeof(line), "[replay] warn header speed recorded=%s live=%s\n",
                     header_speed.c_str(), live_speed.c_str());
            print_line(line);
        }
        if (!header_renderer.empty() && header_renderer != renderer_name()) {
            snprintf(line, sizeof(line), "[replay] warn header renderer recorded=%s live=%s\n",
                     header_renderer.c_str(), renderer_name());
            print_line(line);
        }
        if (!header_audio.empty() && header_audio != audio_name()) {
            snprintf(line, sizeof(line), "[replay] warn header audio recorded=%s live=%s\n",
                     header_audio.c_str(), audio_name());
            print_line(line);
        }
        g_replay = std::move(replay);
        g_replay_on = true;
        update_active_bits(kActiveReplay, 0);
    }
    flush_out();
    return true;
}

bool replaying() {
    std::lock_guard<OwnedMutex> lock(g_mu);
    return g_replay_on;
}

void drain() {
    std::vector<Event> events;
    {
        std::lock_guard<OwnedMutex> lock(g_mu);
        if (g_queue.empty()) {
            return;
        }
        events.swap(g_queue);
        // Written with the lock held so a sink cannot close underneath.
        write_events(events);
    }
}

void taint(const char* reason, int only_sink) {
    std::lock_guard<OwnedMutex> lock(g_mu);
    if (!g_record_on) {
        return;
    }
    Event ev;
    ev.kind = Event::Taint;
    ev.reason = reason;
    ev.only_sink = only_sink;
    g_queue.push_back(std::move(ev));
}

int bookmark(const std::string& note, const std::string& shot) {
    std::lock_guard<OwnedMutex> lock(g_mu);
    const int n = g_next_mark++;
    if (g_record_on) {
        std::string cut = note.size() > 400 ? note.substr(0, 400) : note;
        g_pending_marks.push_back(PendingMark{n, json_escape(cut), json_escape(shot)});
    }
    return n;
}

int next_bookmark_number() {
    std::lock_guard<OwnedMutex> lock(g_mu);
    return g_next_mark;
}

bool exit_requested(int& code, bool& mismatch) {
    const int value = g_exit_code.load(std::memory_order_acquire);
    if (value < 0) {
        return false;
    }
    code = value;
    mismatch = g_exit_mismatch.load(std::memory_order_relaxed);
    return true;
}

void finish(const char* reason, int code) {
    for (int sink = 0; sink < kSinkCount; sink++) {
        stop_sink(static_cast<Sink>(sink), reason, code);
    }
}

// --- crash path -----------------------------------------------------------------------

namespace {

#if defined(_WIN32)
int raw_open_append(const char* path) {
    return _open(path, _O_WRONLY | _O_APPEND | _O_BINARY);
}
void raw_write(int fd, const char* data, int size) {
    while (size > 0) {
        const int n = _write(fd, data, static_cast<unsigned>(size));
        if (n <= 0) return;
        data += n;
        size -= n;
    }
}
void raw_close(int fd) {
    _close(fd);
}
#else
int raw_open_append(const char* path) {
    return ::open(path, O_WRONLY | O_APPEND);
}
void raw_write(int fd, const char* data, int size) {
    while (size > 0) {
        const ssize_t n = ::write(fd, data, static_cast<size_t>(size));
        if (n <= 0) return;
        data += n;
        size -= static_cast<int>(n);
    }
}
void raw_close(int fd) {
    ::close(fd);
}
#endif

}  // namespace

void crash_finish() {
    // A thread that crashed while holding the lock would hang a blocking lock,
    // and a try_lock by the thread that owns the mutex is undefined. The queue
    // and the files may be half-written in that case, so nothing is written.
    if (g_mu.owned_by_this_thread() || !g_mu.try_lock()) {
        return;
    }
    char line[8192];
    for (SinkState& sink : g_sinks) {
        if (!sink.open || sink.raw_path[0] == '\0') {
            continue;
        }
        // Lines already handed to stdio are flushed after every drain, so the
        // file ends on a whole line unless the crash hit a drain.
        if (sink.file != nullptr) {
            fflush(sink.file);
        }
        const int fd = raw_open_append(sink.raw_path);
        if (fd < 0) {
            continue;
        }
        uint32_t segments = sink.segments;
        for (const Event& ev : g_queue) {
            const int n = clamp_len(format_event(ev, sink, line, sizeof(line)), sizeof(line));
            if (n > 0) {
                raw_write(fd, line, n);
                if (ev.kind == Event::Seg) segments++;
            }
        }
        if (g_open.valid) {
            const int n = clamp_len(format_event(segment_event(g_open), sink, line, sizeof(line)),
                                    sizeof(line));
            if (n > 0) {
                raw_write(fd, line, n);
                segments++;
            }
        }
        const int n = clamp_len(
            snprintf(line, sizeof(line),
                     "{\"t\":\"end\",\"reason\":\"crash\",\"code\":-1,\"segments\":%u}\n", segments),
            sizeof(line));
        raw_write(fd, line, n);
        raw_close(fd);
        sink.open = false;
    }
    g_record_on = false;
    g_mu.unlock();
}

}  // namespace input_record
}  // namespace ogre
