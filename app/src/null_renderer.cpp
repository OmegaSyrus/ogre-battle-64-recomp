// Ogre Battle 64: Person of Lordly Caliber - null renderer.
//
// Implements ultramodern::renderer::RendererContext without a GPU. Used by the
// native build when RT64 is disabled (-DOGRE_USE_RT64=OFF) and by the
// WebAssembly build (docs/WEB-PORT.md §8).
//
// It accepts display-list submissions, tracks basic statistics (plan §14) and
// logs boot milestones (plan §13). It never creates a graphics context and
// never links against RT64.
//
// Since milestone 6 (plan §15) it also runs the F3DEX2 workload analyzer
// (gbi.hpp) over every display list, so the browser-renderer decision can be
// made from real data about what Ogre Battle 64 actually submits. The
// aggregate stats are exported to the web page via ogre_gfx_stats().

//
// It also computes the display-list hash (dl_hash.hpp): the headless build's
// substitute for a picture in a test. See "Display-list hash" below.

#include "renderer.hpp"

#include <atomic>
#include <cstdio>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>

#include "ultramodern/renderer_context.hpp"
#include "ultramodern/ultramodern.hpp"

// XXH3-64, header-only in this translation unit (as in web_renderer.cpp).
#define XXH_INLINE_ALL
#include "xxHash/xxhash.h"

#include "dl_hash.hpp"
#include "gbi.hpp"
#include "milestones.hpp"

namespace ogre {

namespace {

std::atomic<uint32_t> g_display_list_count{0};

// ============================================================================
// Display-list hash
// ============================================================================
//
// For each graphics task, send_dl identifies the ucode and hashes the task's
// display list in execution order. The hash is keyed by the ucode: a value is
// only comparable with a value of the same ucode.
//
// Ucode identification. RT64's GBIManager::getGBIForUCode hashes the raw RDRAM
// bytes of the ucode text with XXH3-64 at each database length
// (docs/guides/emulator-first.md §3). The three entries below are the ones this
// game uses; web_renderer.cpp's kGbiTextSegments carries the same values and
// their provenance. Both F3DEX2 builds and S2DEX2 2.08 share the commands the
// walker interprets: every command is 8 bytes, 0xDE is G_DL (w0 bit 16: 0 push,
// 1 branch; w1 the segmented target), 0xDF is G_ENDDL, and 0xDB with index 0x06
// is G_MOVEWORD G_MW_SEGMENT. A ucode that matches no entry is not walked: its
// family, and so where its list ends, is unknown, and its hash is 0.
//
// What is hashed (OGRE_DL_HASH):
//
// - `raw` (the default): both words of every command the walk executes, in
//   order, from the task's data_ptr through every G_DL push and branch to the
//   final G_ENDDL. Pointer words (vertex and matrix addresses, texture images,
//   segment bases, G_DL targets, colour and depth images) are hashed as numbers.
//   L4 measured them stable across runs: the port zero-fills RDRAM and the
//   game's allocations repeat, so the same frame gives the same words. Two free
//   title runs gave the same hash for each of 413 tasks; two replays into the
//   mission field shared 1556 of about 1577 per-task hashes, the rest being
//   frames that only one run submitted.
// - `deref`: the plan's fallback, kept for measurement. The same walk, but for
//   the commands whose address word is known for the identified family, the
//   address is dropped and the bytes it points at are hashed instead. It is
//   less stable than `raw`: on the Load Game screen two replays shared 1 of 85
//   deref hashes and all 62 raw hashes, so the pointed-at bytes (matrices in the
//   dumped task) differ between runs where the command words do not. The cause
//   is not established. Two candidates: the runtime signals sp_complete before
//   send_dl (ultramodern events.cpp, gfx_thread_func), so the game may rewrite
//   the data while it is read; or the data depends on retrace timing.
//
// In `deref`, for the commands whose address
//   word is known for the identified family, the address is dropped and the
//   bytes it points at are hashed instead (see hash_command_deref). Colour and
//   depth image addresses are dropped without reading them: they point at
//   framebuffers, whose contents are the previous frame. Segment bases and G_DL
//   targets are dropped; the walk follows them, so what they point at is hashed
//   as commands.

enum class UcodeFamily : uint8_t { Unknown, F3DEX2, S2DEX2 };

struct KnownUcode {
    uint32_t length;
    uint64_t hash;
    UcodeFamily family;
    const char* name;
};

constexpr KnownUcode kKnownUcodes[] = {
    {0x1390, 0xCF55FAE288BFE48Dull, UcodeFamily::F3DEX2, "F3DEX2.fifo 2.08"},
    {0x1390, 0x4C12DAE0534D7135ull, UcodeFamily::F3DEX2, "F3DEX2.NON_FIFO 2.08"},
    {0x18C0, 0x9300F34F3B438634ull, UcodeFamily::S2DEX2, "S2DEX2.fifo 2.08"},
};

// The game's RDRAM. Display lists and the data they point at live here; an
// address past it is a bad pointer and is hashed as a marker, not read.
constexpr uint32_t kGuestRam = 0x00800000u;

// Logical guest reads at a physical address. The runtime stores each 32-bit
// word in host order (gbi.cpp's rd32), so a halfword is at `addr ^ 2` and a
// byte at `addr ^ 3` (tools/rdram.py).
inline uint32_t rd_word(const uint8_t* rdram, uint32_t phys) {
    uint32_t value;
    memcpy(&value, rdram + (phys & ~3u), 4);
    return value;
}
inline uint16_t rd_half(const uint8_t* rdram, uint32_t phys) {
    uint16_t value;
    memcpy(&value, rdram + ((phys & ~1u) ^ 2u), 2);
    return value;
}
inline uint8_t rd_byte(const uint8_t* rdram, uint32_t phys) {
    return rdram[phys ^ 3u];
}

enum class HashMode : uint8_t { Raw, Deref };

HashMode hash_mode_from_env() {
    const char* value = getenv("OGRE_DL_HASH");
    if (value != nullptr && strcmp(value, "deref") == 0) {
        return HashMode::Deref;
    }
    return HashMode::Raw;
}

struct DlHashResult {
    uint64_t hash = 0;
    uint32_t commands = 0;
    uint32_t regions = 0;       // pointed-at regions hashed (deref)
    uint32_t bad_pointers = 0;  // addresses outside guest RAM
    bool complete = false;      // reached the final G_ENDDL
};

class DlHasher {
  public:
    DlHasher() : state_(XXH3_createState()) {}
    ~DlHasher() { XXH3_freeState(state_); }
    DlHasher(const DlHasher&) = delete;
    DlHasher& operator=(const DlHasher&) = delete;

    // `dump`: print every command and every hashed region (OGRE_DL_HASH_DUMP).
    DlHashResult run(const uint8_t* rdram, uint32_t dl_address, UcodeFamily family,
                     HashMode mode, bool dump = false) {
        rdram_ = rdram;
        family_ = family;
        mode_ = mode;
        dump_ = dump;
        result_ = DlHashResult{};
        memset(segments_, 0, sizeof(segments_));
        timg_ = TextureImage{};
        XXH3_64bits_reset(state_);

        uint32_t stack[kStackDepth];
        uint32_t depth = 0;
        uint32_t pc = dl_address & 0x1FFFFFFFu;
        for (uint32_t budget = kCommandBudget; budget > 0; budget--) {
            if (pc >= kGuestRam || pc + 8 > kGuestRam) {
                marker(0xBAD0DD1Cu);
                result_.bad_pointers++;
                break;
            }
            const uint32_t w0 = rd_word(rdram_, pc);
            const uint32_t w1 = rd_word(rdram_, pc + 4);
            const uint8_t op = static_cast<uint8_t>(w0 >> 24);
            if (dump_) {
                printf("[dl-dump] %06X: %08X %08X\n", pc, w0, w1);
            }
            pc += 8;
            result_.commands++;

            if (op == gbi::OP_ENDDL) {
                words(w0, w1);
                if (depth == 0) {
                    result_.complete = true;
                    break;
                }
                pc = stack[--depth];
                continue;
            }
            if (op == gbi::OP_DL) {
                words(w0, mode_ == HashMode::Raw ? w1 : 0u);
                const uint32_t target = gbi::resolve_address(segments_, w1);
                if (((w0 >> 16) & 0xFFu) == gbi::DL_PUSH) {
                    if (depth >= kStackDepth) {
                        marker(0xBAD05EC0u);
                        break;
                    }
                    stack[depth++] = pc;
                }
                pc = target;
                continue;
            }
            if (op == gbi::OP_MOVEWORD && ((w0 >> 16) & 0xFFu) == gbi::MW_SEGMENT) {
                gbi::set_segment_from_moveword(segments_, w0, w1);
                words(w0, mode_ == HashMode::Raw ? w1 : 0u);
                continue;
            }
            if (mode_ == HashMode::Raw) {
                words(w0, w1);
            } else {
                hash_command_deref(op, w0, w1);
            }
        }
        result_.hash = XXH3_64bits_digest(state_);
        return result_;
    }

  private:
    // F3DEX2 keeps 18 return addresses; S2DEX2 fewer. A deeper list is corrupt.
    static constexpr uint32_t kStackDepth = 32;
    static constexpr uint32_t kCommandBudget = 1u << 20;
    // The largest pointed-at region hashed (a 320x240 32-bit image is 300 KiB).
    static constexpr uint32_t kRegionCap = 1u << 20;

    struct TextureImage {
        uint32_t address = 0;  // physical
        uint32_t width = 0;    // texels
        uint32_t siz = 0;      // G_IM_SIZ_*
        bool valid = false;
    };

    void words(uint32_t w0, uint32_t w1) {
        const uint32_t pair[2] = {w0, w1};
        XXH3_64bits_update(state_, pair, sizeof(pair));
    }

    void marker(uint32_t value) {
        XXH3_64bits_update(state_, &value, sizeof(value));
    }

    uint32_t resolve(uint32_t address) const {
        return gbi::resolve_address(segments_, address);
    }

    // Hashes the logical bytes [phys, phys + length) as the enclosing whole
    // words (the RDRAM layout is a fixed function of the logical bytes, word by
    // word), preceded by the length.
    void region(uint32_t phys, uint32_t length) {
        if (length == 0) {
            marker(0u);
            return;
        }
        if (length > kRegionCap || phys >= kGuestRam || length > kGuestRam - phys) {
            marker(0xBAD0AD0Du);
            result_.bad_pointers++;
            return;
        }
        const uint32_t begin = phys & ~3u;
        const uint32_t end = (phys + length + 3u) & ~3u;
        marker(length);
        XXH3_64bits_update(state_, rdram_ + begin, end - begin);
        result_.regions++;
        if (dump_) {
            printf("[dl-dump]   region %06X+%X %016llX\n", phys, length,
                   static_cast<unsigned long long>(XXH3_64bits(rdram_ + begin, end - begin)));
        }
    }

    // Texel bytes for `texels` texels of size `siz` (4b = half a byte).
    static uint32_t texel_bytes(uint32_t texels, uint32_t siz) {
        return (texels << siz) >> 1;
    }

    // An S2DEX2 uObjTxtr (24 bytes): the struct without its image pointer, then
    // the image bytes it loads. gs2dex.h: block tsize = bytes / 8 - 1; tile
    // twidth = row bytes / 2 - 1 and theight = rows * 4 - 1; TLUT pnum =
    // entries - 1, 2 bytes each.
    void obj_txtr(uint32_t phys) {
        if (phys >= kGuestRam || phys + 24 > kGuestRam) {
            marker(0xBAD07C7Bu);
            result_.bad_pointers++;
            return;
        }
        const uint32_t type = rd_word(rdram_, phys);
        const uint32_t image = resolve(rd_word(rdram_, phys + 4));
        words(type, 0u);
        region(phys + 8, 16);
        const uint32_t a = rd_half(rdram_, phys + 0x0A);
        const uint32_t b = rd_half(rdram_, phys + 0x0C);
        switch (type) {
            case 0x00001033u: region(image, (a + 1u) * 8u); break;            // G_OBJLT_TXTRBLOCK
            case 0x00FC1034u: region(image, (a + 1u) * 2u * ((b + 1u) / 4u)); break;  // TXTRTILE
            case 0x00000030u: region(image, (a + 1u) * 2u); break;            // G_OBJLT_TLUT
            default: marker(0x7E7E7E7Eu); break;
        }
    }

    // An S2DEX2 uObjBg (40 bytes): the struct without imagePtr (+0x10), then the
    // image: imageW (+0x02) and imageH (+0x0A) are u10.2, imageSiz is the byte
    // at +0x17.
    void obj_bg(uint32_t phys) {
        if (phys >= kGuestRam || phys + 40 > kGuestRam) {
            marker(0xBAD0B6B6u);
            result_.bad_pointers++;
            return;
        }
        region(phys, 0x10);
        region(phys + 0x14, 40 - 0x14);
        const uint32_t image = resolve(rd_word(rdram_, phys + 0x10));
        const uint32_t width = rd_half(rdram_, phys + 0x02) >> 2;
        const uint32_t height = rd_half(rdram_, phys + 0x0A) >> 2;
        const uint32_t siz = rd_byte(rdram_, phys + 0x17) & 3u;
        region(image, texel_bytes(width, siz) * height);
    }

    // The fallback: the address word of each command whose layout is known for
    // the identified family is replaced by the bytes it points at.
    void hash_command_deref(uint8_t op, uint32_t w0, uint32_t w1) {
        // RDP commands, passed through unchanged by both families.
        switch (op) {
            case gbi::OP_SETTIMG:
                timg_.address = resolve(w1);
                timg_.siz = (w0 >> 19) & 3u;
                timg_.width = (w0 & 0xFFFu) + 1u;
                timg_.valid = true;
                words(w0, 0u);
                return;
            case gbi::OP_LOADBLOCK: {
                words(w0, w1);
                const uint32_t uls = (w0 >> 12) & 0xFFFu;
                const uint32_t lrs = (w1 >> 12) & 0xFFFu;
                if (!timg_.valid || lrs < uls) {
                    marker(0x7E7E0001u);
                    return;
                }
                region(timg_.address + texel_bytes(uls, timg_.siz),
                       texel_bytes(lrs - uls + 1u, timg_.siz));
                return;
            }
            case gbi::OP_LOADTILE: {
                words(w0, w1);
                const uint32_t x0 = ((w0 >> 12) & 0xFFFu) >> 2;
                const uint32_t y0 = (w0 & 0xFFFu) >> 2;
                const uint32_t x1 = ((w1 >> 12) & 0xFFFu) >> 2;
                const uint32_t y1 = (w1 & 0xFFFu) >> 2;
                if (!timg_.valid || x1 < x0 || y1 < y0) {
                    marker(0x7E7E0002u);
                    return;
                }
                const uint32_t stride = texel_bytes(timg_.width, timg_.siz);
                const uint32_t row = texel_bytes(x1 - x0 + 1u, timg_.siz);
                if (static_cast<uint64_t>(row) * (y1 - y0 + 1u) > kRegionCap) {
                    marker(0xBAD0AD0Du);
                    return;
                }
                for (uint32_t y = y0; y <= y1; y++) {
                    region(timg_.address + y * stride + texel_bytes(x0, timg_.siz), row);
                }
                return;
            }
            case gbi::OP_LOADTLUT: {
                words(w0, w1);
                const uint32_t first = ((w0 >> 12) & 0xFFFu) >> 2;
                const uint32_t last = ((w1 >> 12) & 0xFFFu) >> 2;
                if (!timg_.valid || last < first) {
                    marker(0x7E7E0003u);
                    return;
                }
                region(timg_.address + first * 2u, (last - first + 1u) * 2u);
                return;
            }
            case gbi::OP_SETCIMG:
            case gbi::OP_SETZIMG:
                words(w0, 0u);
                return;
            default:
                break;
        }

        // gsDma2p length, the same encoding in F3DEX2 G_MOVEMEM and S2DEX2
        // G_OBJ_MOVEMEM: ((len - 1) / 8) in w0 bits 19-23.
        const uint32_t dma_length = (((w0 >> 19) & 0x1Fu) + 1u) * 8u;

        if (family_ == UcodeFamily::F3DEX2) {
            switch (op) {
                case gbi::OP_VTX:  // n vertices of 16 bytes, n in w0 bits 12-19
                    words(w0, 0u);
                    region(resolve(w1), ((w0 >> 12) & 0xFFu) * 16u);
                    return;
                case gbi::OP_MTX:  // one 4x4 s15.16 matrix
                    words(w0, 0u);
                    region(resolve(w1), 64u);
                    return;
                case gbi::OP_MOVEMEM:
                    words(w0, 0u);
                    region(resolve(w1), dma_length);
                    return;
                default:
                    break;
            }
        } else if (family_ == UcodeFamily::S2DEX2) {
            switch (op) {
                case 0x01:  // G_OBJ_RECTANGLE, uObjSprite
                case 0x02:  // G_OBJ_SPRITE
                case 0xDA:  // G_OBJ_RECTANGLE_R
                    words(w0, 0u);
                    region(resolve(w1), 24u);
                    return;
                case 0x05:  // G_OBJ_LOADTXTR, uObjTxtr
                    words(w0, 0u);
                    obj_txtr(resolve(w1));
                    return;
                case 0x06:  // G_OBJ_LDTX_SPRITE, uObjTxSprite = uObjTxtr + uObjSprite
                case 0x07:  // G_OBJ_LDTX_RECT
                case 0x08:  // G_OBJ_LDTX_RECT_R
                    words(w0, 0u);
                    obj_txtr(resolve(w1));
                    region(resolve(w1) + 24u, 24u);
                    return;
                case 0x09:  // G_BG_1CYC, uObjScaleBg
                case 0x0A:  // G_BG_COPY, uObjBg
                    words(w0, 0u);
                    obj_bg(resolve(w1));
                    return;
                case 0xDC:  // G_OBJ_MOVEMEM
                    words(w0, 0u);
                    region(resolve(w1), dma_length);
                    return;
                default:
                    break;
            }
        }
        words(w0, w1);
    }

    const uint8_t* rdram_ = nullptr;
    UcodeFamily family_ = UcodeFamily::Unknown;
    HashMode mode_ = HashMode::Deref;
    bool dump_ = false;
    uint32_t segments_[16] = {};
    TextureImage timg_;
    DlHashResult result_;
    XXH3_state_t* state_;
};

// The last task's values, written on the gfx thread and read on the game thread,
// and a ring of the recent tasks for ogre_dl_seen_since.
std::mutex g_dl_mutex;
uint64_t g_dl_last_ucode = 0;
uint64_t g_dl_last_hash = 0;
uint64_t g_dl_tasks = 0;

struct RecentTask {
    uint64_t number = 0;  // 1-based task number; 0 = empty slot
    uint64_t ucode = 0;
    uint64_t hash = 0;
};
constexpr size_t kRecentTasks = 128;
RecentTask g_dl_recent[kRecentTasks];

struct UcodeId {
    uint64_t key = 0;
    UcodeFamily family = UcodeFamily::Unknown;
    const char* name = "unknown";
};

UcodeId identify_ucode(const uint8_t* rdram, const OSTask* task) {
    UcodeId id;
    const uint32_t base = static_cast<uint32_t>(task->t.ucode) & 0x1FFFFFFFu;
    uint32_t hashed_length = 0;
    uint64_t hashed = 0;
    for (const KnownUcode& known : kKnownUcodes) {
        if (base >= kGuestRam || known.length > kGuestRam - base) {
            continue;
        }
        if (known.length != hashed_length) {
            hashed = XXH3_64bits(rdram + base, known.length);
            hashed_length = known.length;
        }
        if (hashed == known.hash) {
            id.key = known.hash;
            id.family = known.family;
            id.name = known.name;
            return id;
        }
    }
    const uint32_t size = static_cast<uint32_t>(task->t.ucode_size);
    if (base < kGuestRam && size > 0 && size <= kGuestRam - base) {
        id.key = XXH3_64bits(rdram + base, size);
    }
    return id;
}

bool env_flag(const char* name) {
    const char* value = getenv(name);
    return value != nullptr && value[0] != '\0' && strcmp(value, "0") != 0;
}

// Hashes one graphics task and publishes the result.
void hash_task(const uint8_t* rdram, const OSTask* task) {
    static DlHasher hasher;
    static const HashMode mode = hash_mode_from_env();
    static const bool log_each = env_flag("OGRE_DL_HASH_LOG");
    static uint32_t unknown_logged = 0;
    // OGRE_DL_HASH_DUMP=<n>: print the commands and regions of task n.
    static const uint64_t dump_task = [] {
        const char* value = getenv("OGRE_DL_HASH_DUMP");
        return value != nullptr ? strtoull(value, nullptr, 10) : 0ull;
    }();

    uint64_t number;
    {
        std::lock_guard<std::mutex> lock(g_dl_mutex);
        number = g_dl_tasks + 1;
    }
    const UcodeId id = identify_ucode(rdram, task);
    DlHashResult result;
    if (id.family != UcodeFamily::Unknown) {
        const bool dump = dump_task != 0 && number == dump_task;
        if (dump) {
            printf("[dl-dump] task=%llu ucode=%016llX data=0x%08X\n",
                   static_cast<unsigned long long>(number), static_cast<unsigned long long>(id.key),
                   static_cast<unsigned>(task->t.data_ptr));
        }
        result = hasher.run(rdram, static_cast<uint32_t>(task->t.data_ptr), id.family, mode, dump);
    } else if (unknown_logged < 4) {
        unknown_logged++;
        printf("[dl] unknown ucode 0x%08X (key %016llX): display list not hashed\n",
               static_cast<unsigned>(task->t.ucode), static_cast<unsigned long long>(id.key));
    }
    uint64_t tasks;
    {
        std::lock_guard<std::mutex> lock(g_dl_mutex);
        g_dl_last_ucode = id.key;
        g_dl_last_hash = result.hash;
        tasks = ++g_dl_tasks;
        g_dl_recent[tasks % kRecentTasks] = RecentTask{tasks, id.key, result.hash};
    }
    if (log_each) {
        printf("[dl] task=%llu ucode=%016llX (%s) data=0x%08X hash=%016llX cmds=%u regions=%u "
               "bad=%u%s\n",
               static_cast<unsigned long long>(tasks), static_cast<unsigned long long>(id.key),
               id.name, static_cast<unsigned>(task->t.data_ptr),
               static_cast<unsigned long long>(result.hash), result.commands, result.regions,
               result.bad_pointers, result.complete ? "" : " incomplete");
    }
}


// Aggregate analyzer state. send_dl runs on the runtime's gfx thread; the web
// page reads it from the JS main thread via ogre_gfx_stats(), so both the
// stats and the snapshot buffer are mutex-guarded.
gbi::WorkloadStats g_workload;
std::mutex g_stats_mutex;
char g_stats_snapshot[4096];

void refresh_stats_snapshot() {
    std::string summary = gbi::format_summary(g_workload);
    snprintf(g_stats_snapshot, sizeof(g_stats_snapshot), "%s", summary.c_str());
}

class NullRenderer final : public ultramodern::renderer::RendererContext {
  public:
    NullRenderer() {
        setup_result = ultramodern::renderer::SetupResult::Success;
        chosen_api = ultramodern::renderer::GraphicsApi::Auto;
        OGRE_MILESTONE("RENDERER", "null renderer initialized (no GPU)");
    }

    bool valid() override { return true; }

    bool update_config(const ultramodern::renderer::GraphicsConfig& old_config,
                       const ultramodern::renderer::GraphicsConfig& new_config) override {
        return false;
    }

    void enable_instant_present() override {}

    void send_dl(const OSTask* task) override {
        const unsigned frame = ++display_list_count_;
        g_display_list_count.fetch_add(1, std::memory_order_relaxed);

        // The display-list hash (dl_hash.hpp). The runtime calls send_dl before
        // dp_complete, so the game has not reused the list's memory yet.
        if (rdram_ != nullptr) {
            hash_task(rdram_, task);
        }

        // Run the F3DEX2 workload analyzer (plan §15, milestone 6).
        if (rdram_ != nullptr) {
            const uint32_t dl_offset = task->t.data_ptr & 0x3FFFFFF;
            {
                std::lock_guard<std::mutex> lock(g_stats_mutex);
                gbi::analyze_dl(rdram_, dl_offset, task->t.data_size, g_workload);
            }
        }

        // Instrumentation (plan §14): first 16 DLs + every 300th, plus a
        // lightweight per-task summary. OB64's gfx ucode is F3DEX 2.08.
        if (frame <= 16 || (frame % 300) == 0) {
            printf("[renderer] send_dl frame=%u type=%u ucode=0x%08X ucode_data=0x%08X "
                   "data_ptr=0x%08X data_size=0x%X\n",
                   frame, static_cast<unsigned>(task->t.type), static_cast<unsigned>(task->t.ucode),
                   static_cast<unsigned>(task->t.ucode_data), static_cast<unsigned>(task->t.data_ptr),
                   static_cast<unsigned>(task->t.data_size));
            OGRE_MILESTONE("RSP", "display list submitted (frame %u, type %u, ucode 0x%08X, data_ptr 0x%08X)",
                           frame, static_cast<unsigned>(task->t.type),
                           static_cast<unsigned>(task->t.ucode), static_cast<unsigned>(task->t.data_ptr));
        }

        // Refresh the exported stats snapshot (cheap: only every task; a page
        // poll just reads the last snapshot).
        {
            std::lock_guard<std::mutex> lock(g_stats_mutex);
            refresh_stats_snapshot();
        }

        // Periodic workload summary (plan §15): first task + every 50th, so a
        // long-running native session shows what the game actually submits.
        if (frame == 1 || (frame % 50) == 0) {
            std::lock_guard<std::mutex> lock(g_stats_mutex);
            std::string summary = gbi::format_summary(g_workload);
            OGRE_MILESTONE("GFX-WORKLOAD", "%s", summary.c_str());
        }
    }

    void send_dummy_workload(uint32_t fb_address) override {
        OGRE_MILESTONE("VI", "dummy workload fb=0x%08X", fb_address);
    }

    void update_screen() override {
        const unsigned frame = ++vi_swap_count_;
        if (frame <= 16 || (frame % 300) == 0) {
            printf("[renderer] update_screen (VI swap) count=%u\n", frame);
            OGRE_MILESTONE("VI", "update_screen (VI swap) count=%u", frame);
        }
    }

    void shutdown() override {
        std::lock_guard<std::mutex> lock(g_stats_mutex);
        refresh_stats_snapshot();
        OGRE_MILESTONE("RENDERER", "null renderer shut down (%u DLs, %u VI swaps)",
                       display_list_count_.load(), vi_swap_count_.load());
        OGRE_MILESTONE("GFX-WORKLOAD", "%s", g_stats_snapshot);
    }

    uint32_t get_display_framerate() const override { return 60; }

    float get_resolution_scale() const override { return 1.0f; }

    void set_rdram(uint8_t* rdram) { rdram_ = rdram; }

  private:
    std::atomic<unsigned int> vi_swap_count_{0};
    std::atomic<unsigned int> display_list_count_{0};
    uint8_t* rdram_ = nullptr;
};

NullRenderer* g_active_renderer = nullptr;

}  // namespace

uint32_t display_list_count() {
    return g_display_list_count.load(std::memory_order_relaxed);
}

std::unique_ptr<ultramodern::renderer::RendererContext> create_renderer(
    uint8_t* rdram, ultramodern::renderer::WindowHandle window_handle, bool developer_mode) {
    (void)window_handle;
    (void)developer_mode;
    auto renderer = std::make_unique<NullRenderer>();
    renderer->set_rdram(rdram);
    g_active_renderer = renderer.get();
    return renderer;
}

}  // namespace ogre

extern "C" {

// The njpeg readback asks the renderer to make its render targets visible in
// RDRAM before the CPU copies a framebuffer (see tools/njpeg_readback.py). The
// null renderer draws nothing, so there is nothing to write back; the game's own
// RDRAM contents are already what the CPU should read.
void ogre_sync_framebuffers() {
}

// Returns the accumulated graphics-workload summary (milestone 6). The buffer
// is valid until the next call; the web shell copies it with UTF8ToString.
const char* ogre_gfx_stats() {
    std::lock_guard<std::mutex> lock(ogre::g_stats_mutex);
    return ogre::g_stats_snapshot;
}

bool ogre_dl_last(uint64_t* ucode, uint64_t* hash, uint64_t* tasks) {
    std::lock_guard<std::mutex> lock(ogre::g_dl_mutex);
    if (ucode != nullptr) *ucode = ogre::g_dl_last_ucode;
    if (hash != nullptr) *hash = ogre::g_dl_last_hash;
    if (tasks != nullptr) *tasks = ogre::g_dl_tasks;
    return ogre::g_dl_tasks != 0;
}

int ogre_dl_seen_since(uint64_t first_task, uint64_t ucode, uint64_t hash, uint64_t* tasks_seen) {
    std::lock_guard<std::mutex> lock(ogre::g_dl_mutex);
    const uint64_t last = ogre::g_dl_tasks;
    if (first_task == 0) {
        first_task = 1;
    }
    if (tasks_seen != nullptr) {
        *tasks_seen = last >= first_task ? last - first_task + 1 : 0;
    }
    if (last < first_task) {
        return 0;
    }
    if (last - first_task + 1 > ogre::kRecentTasks) {
        return -1;
    }
    for (uint64_t n = first_task; n <= last; n++) {
        const ogre::RecentTask& task = ogre::g_dl_recent[n % ogre::kRecentTasks];
        if (task.number == n && task.ucode == ucode && task.hash == hash) {
            return 1;
        }
    }
    return 0;
}

uint64_t ogre_dl_last_hash() {
    std::lock_guard<std::mutex> lock(ogre::g_dl_mutex);
    return ogre::g_dl_last_hash;
}

uint64_t ogre_dl_last_ucode() {
    std::lock_guard<std::mutex> lock(ogre::g_dl_mutex);
    return ogre::g_dl_last_ucode;
}

}  // extern "C"
