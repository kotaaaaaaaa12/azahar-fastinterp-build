#!/usr/bin/env python3
"""Apply local patches to the cloned Azahar source tree.

Usage: python3 patch-azahar.py <path-to-azahar-source>

Patches:
1. tsl::robin_map fallback for generic builds.
   Upstream Azahar's CMakeLists assumes tsl::robin_map comes from the system
   or from dynarmic's bundled copy, but dynarmic is never added on generic
   (non-x86_64/arm64) targets such as WebAssembly, while video_core and
   citra_libretro link tsl::robin_map unconditionally. Add the bundled
   robin-map subdirectory explicitly when the target is missing.
2. LibreSSL arc4random on Emscripten.
   The bundled LibreSSL's crypto/compat/arc4random.h has no Emscripten
   branch and hits #error "No arc4random hooks defined for this platform."
   Emscripten's libc provides getentropy (HAVE_GETENTROPY=1), and the Linux
   hooks (pthread mutex + getentropy) compile and work as-is, so route
   __EMSCRIPTEN__ to arc4random_linux.h.
3. arm_tick_counts for FastInterp on generic builds.
   Core::TicksForInstruction is defined in arm/dynarmic/arm_tick_counts.cpp,
   which upstream only compiles on x86_64/arm64 (Dynarmic hosts), but
   FastInterp calls it on every platform. Without it the WASM link leaves
   an aborting missing-function stub that FastInterp hits when compiling
   its first block. The file is self-contained (no dynarmic dependency),
   so add it to the FastInterp (NOT MSVC) source block.
4. SetCurrentThreadName on Emscripten.
   Emscripten has no pthread_setname_np; the generic POSIX branch would
   leave another aborting missing-function stub that fires when Azahar
   names its threads. Make it a no-op on Emscripten.
5. USING_GLES for the Emscripten libretro build.
   Without it the core requests a desktop OpenGL 4.3 core-profile HW
   context (RETRO_HW_CONTEXT_OPENGL_CORE), which a WebGL2 frontend
   cannot provide; context_reset then fails to load GL functions and
   returns silently, so the game never loads and RetroArch sits in its
   menu uploading empty frames. Android gets USING_GLES; Emscripten
   (WebGL2 = OpenGL ES 3) needs the same treatment so the core asks for
   RETRO_HW_CONTEXT_OPENGLES3 instead.
6. Defer the game load from context_reset to the first retro_run on
   Emscripten. With patch 5 the core boots and starts loading, but the
   rasterizer's first glEnableVertexAttribArray crashes inside
   Emscripten's GL emulation (GL.currentContext.clientBuffers is not
   populated for the context that is current during context_reset in
   the EmulatorJS frontend). During retro_run the HW context is
   guaranteed current by the libretro contract, so load there instead.
   (Kept even though the GL path was later abandoned for the software
   renderer: loading in retro_run is harmless and better defined.)
7. Allocate only the Old 3DS FCRAM (128MB) on Emscripten when the
   frontend selected Old 3DS mode. Upstream always reserves the New
   3DS FCRAM (256MB); under the iOS per-process memory ceiling the
   extra 128MB of WASM heap helps push the page into a jetsam kill
   during game loading. MemorySystem is constructed from System::Init
   during Load, after core options are parsed, so the mode is known.
8. Sparse page-table refs on Emscripten. Each process PageTable holds
   a dense array of 1M MemoryRef (40 bytes each = ~40MB, ~49MB with
   the pointer and attribute arrays), and dozens of processes are
   created at boot, which grew the WASM heap by ~1.5GB in one step and
   got the page killed at the moment the game started. On Emscripten,
   store the refs in an unordered_map holding only mapped pages; the
   raw pointer array (used by the CPU cores) is unchanged.
9. Report savestates as unsupported on Emscripten. Measured locally
   with a native build + allocation tracing: retro_serialize_size()
   performs a FULL SaveStateBuffer() serialization (a growing
   ostringstream holding the whole system state, FCRAM included) plus
   a ZSTD compression of it, and RetroArch calls it while setting up
   a loaded game. The transient allocations reach ~1.5GB for a real
   game and the page is killed by iOS at the moment the game starts.
   Returning 0 makes the frontend skip savestate setup entirely.
   (Kept, but note: run #15/r14 showed the on-device spike unchanged
   to the byte, so this frontend apparently does not call it at load;
   it remains a real allocation bomb for any frontend that does.)
10. Heap checkpoints (diagnostic, temporary). Report the WASM heap
    size at load milestones (libretro entry, System::Init stages,
    AppLoader::Load, first frames) via a fire-and-forget fetch() to
    /heapchk/<stage>/<MB>, captured by the frontend's request log in
    the exported diagnostics, pinpointing where the ~1.5GB growth
    happens.
13. WebGL2 shader compatibility (GL port, stage 1). Azahar's GL
    shaders target GLSL ES 3.20: the preamble version, the
    layout(binding = N) qualifiers (an ES 3.10 feature) and the
    samplerBuffer LUTs all fail to compile under WebGL2's GLSL
    ES 3.00, which is why the GL profile died in Emscripten's GL
    layer. In gl_shader_util.cpp: emit a "#version 300 es" preamble
    on Emscripten, rewrite generated sources before compiling (strip
    binding/set items from layout(...) lists; turn the three LUT
    samplerBuffer declarations into sampler2D and their texelFetch
    calls into 2D fetches packed 4096 texels per row), and after a
    successful non-separable link assign the stripped bindings from
    the API side with the same numbers (samplers tex0..2 -> units
    0..2, LUTs -> 3..5, tex_normal -> 6, tex_color -> 7; uniform
    blocks vs_pica_data/vs_data/fs_data -> 0/1/2, matching the
    rasterizer's glBindBufferRange points).
14. Guard the libretro mouse tracker's attribute setup. When its
    shader fails to compile, glGetAttribLocation returns -1 and the
    (GLuint)-1 index makes Emscripten's _glEnableVertexAttribArray
    throw a TypeError (desktop GL would just raise GL_INVALID_VALUE).
    Skip the attribute setup when the location is invalid. (This was
    the first visible GL crash; with patch 13 the shader compiles,
    but the guard is a correctness fix on every platform.)
15. No geometry shaders on Emscripten. WebGL2 has none, but the GL
    shader manager enables the geometry stage whenever per-fragment
    lighting is on. Force the direct vertex->fragment interface
    (the path used when lighting is disabled) instead.
16. LUT textures instead of texture buffers (GL port, stage 1).
    In gl_rasterizer.cpp: allocate the three LUTs as regular 2D
    float textures (4096x64, NEAREST) in the constructor, and make
    the two LUT sync functions stage their data in a persistent
    client-side ring buffer with the same layout/offset semantics
    as the desktop stream buffers (wrap forces a full re-sync, like
    the desktop invalidate), uploading the written range into the
    textures afterwards. The main buffer feeds two textures (RG and
    RGBA views of the same bytes), exactly like the two desktop
    texture-buffer views.
17. Bind the LUT textures as GL_TEXTURE_2D on Emscripten
    (gl_state.cpp), matching patch 16.
18. Remove ES 3.1-only GL calls from the WebGL2 path (GL port,
    stage 1, round 2). The first fastinterp-gl device run trapped
    with "call_indirect to a signature that does not match" inside
    GL renderer construction (after the PicaCore beacon, before the
    after-GPU beacon): glad loads these entry points through the
    frontend's proc-address table, where ES 3.1 functions do not
    exist, leaving an invalid pointer that traps when called.
    a) gl_rasterizer.cpp's constructor ends with
       glEnable(GL_SAMPLE_SHADING) + glMinSampleShading (ES 3.1);
       skip them (and the GL_MULTISAMPLE enable, not an ES cap) on
       Emscripten.
    b) gl_blit_helper.cpp sets helper-program uniforms with
       glProgramUniform* (ES 3.1) at program creation and on every
       blit; route them through helpers that bind the program and
       use glUniform* on Emscripten, restoring the previous binding
       (the state tracker is never desynced).
    Patch 13's source rewrite also strips layout(location = N)
    from uniform declarations (an ES 3.10 feature the fullscreen
    triangle / blit / format-reinterpreter shaders use to pin
    uniform locations); locations then follow declaration order,
    which matches the order the helpers set them in.
19. Skip glObjectLabel on Emscripten (GL port, stage 1, round 3).
    The round-2 core trapped at the same place; identifying the
    trapping function from the device stack trace against locally
    built objects (OpenGL::Surface's constructor: ActiveTexture,
    BindTexture, TexStorage2D, TexParameteri x3, ObjectLabel)
    pinned it to MakeHandle in gl_texture_runtime.cpp, which
    labels every allocated texture when a debug name is present.
    glObjectLabel is KHR_debug (GL 4.3), not WebGL2, so its loaded
    pointer is invalid and the call traps on the first surface
    allocation inside renderer construction.
20. WebGL2 shader-source fixes, round 4, plus compile/link failure
    beacons (diagnostic, temporary). The round-3 core got past
    surface allocation and died in InitOpenGLObjects:
    glVertexAttribPointer(attrib_position) with attrib_position
    == -1, i.e. the present program failed to compile or link.
    GLSL ES 3.00 forbids layout(location = N) on varyings and has
    no default fragment precision, both of which the helper
    shaders rely on; the generated fragment shader also declares
    default precisions for samplerBuffer/uimage2D, types ES 3.00
    does not have. Patch 13's rewrite now strips varying
    locations (stage-aware) and retargets/drops those precision
    lines, and the fragment preamble gains default precisions.
    LoadShader/LoadProgram beacon SHADERFAIL-<type>/LINKFAIL on
    failure so the next device run shows whether any shader still
    fails (Azahar's own log is not captured by the frontend).
21. GL port, stage 1, round 5. The round-4 core passed renderer
    construction, loaded the game and ran frames, then trapped in
    OpenGLState::Apply (54 call_indirect, matching the local
    object): the game set shadow texture state and Apply called
    glBindImageTexture, which WebGL2 does not provide. The
    SHADERFAIL beacons showed vertex shaders still failing: the
    fullscreen-triangle helper redeclares gl_PerVertex, which
    GLSL ES 3.00 forbids. Fixes: strip gl_PerVertex blocks in the
    shader rewrite; skip glBindImageTexture (shadow programs do
    not compile in ES 3.00 anyway); replace the indexed draw's
    glDrawRangeElementsBaseVertex with index rebasing +
    glDrawElements; guard the remaining ES 3.1+/desktop-only
    entry points reachable in the draw/texture paths
    (glCopyImageSubData, glClearTexSubImage, glGetTexImage,
    glGetTextureSubImage, glFramebufferParameteri,
    glTexStorage1D, glTexStorage2DMultisample) so they cannot
    trap; shader fail beacons now carry the shader debug name.
    The guarded copies/clears/downloads are skipped, not emulated
    yet, so some texture content may be stale.
22. GL port, stage 1, round 6. The round-5 core ran the game for
    17 s with top/bottom screens present but gray: the frontend
    log showed Emscripten rejecting glMapBufferRange with
    MAP_UNSYNCHRONIZED, so every stream-buffer Map returned null
    and vertex/uniform/index uploads went to low WASM memory
    instead of the GPU. OGLStreamBuffer now stages through CPU
    memory on Emscripten and uploads with glBufferSubData on
    Unmap (restoring the previous binding). The shader beacons
    also showed the fullscreen-triangle vertex shader still
    failing: fma() is GLSL ES 3.10, and the generated fragment
    shader's TEV combiner uses it too; the rewrite now defines
    fma as a multiply-add macro when a shader uses it.
23. GL port, stage 1, round 7. Round 6 compiled every blit
    shader but all of them failed to link, and construction then
    died with a bare-number error (an uncaught C++ exception
    surfacing as its pointer). The link failures are a varying
    name mismatch desktop GLSL hides by matching layout
    locations: the fullscreen-triangle vertex shader outputs
    "texcoord" while every blit fragment shader inputs
    "tex_coord", and ES 3.00 matches varyings by name; the
    rewrite now renames the whole-word identifier. The exception
    is suspected to be TextureBufferSize querying
    GL_MAX_TEXTURE_BUFFER_SIZE (invalid in WebGL2, leaving the
    value uninitialized); a negative size then made the new
    staging resize throw. TextureBufferSize returns the fixed
    size on Emscripten, the staging resize is guarded, and a
    std::set_terminate handler beacons the exception's what()
    so any future bare-number error names itself.
24. GL port, stage 1, round 8: memory trims. Round 7 rendered
    the game picture for the first time, but iOS jetsammed the
    tab within seconds (heap peak 1.16 GB plus GPU footprint).
    The stream-buffer staging vectors were value-initialized,
    touching all 30 MiB; they are now uninitialized allocations
    touched only where chunks are written. The stream buffer
    sizes are also halved on Emscripten (vertex 16->8 MiB,
    uniform 8->4 MiB, index 2->1 MiB), and the texture buffers
    shrink to 4 KiB since their storage is unused now that the
    LUTs are 2D textures.

All patches are idempotent: running this script twice is a no-op.
"""

import sys
from pathlib import Path

ROBIN_ANCHOR = "find_package(tsl-robin-map QUIET)\n"
ROBIN_INSERT = ROBIN_ANCHOR + """
# Fallback for generic (non-x86_64/arm64) builds: dynarmic is not added on
# these targets, so its bundled robin-map never defines tsl::robin_map even
# though video_core and citra_libretro link against it.
if (NOT TARGET tsl::robin_map)
    add_subdirectory(externals/dynarmic/externals/robin-map)
endif()
"""
ROBIN_MARKER = "Fallback for generic (non-x86_64/arm64) builds"

ARC4_ANCHOR = '#elif defined(__linux__)\n#include "arc4random_linux.h"'
ARC4_INSERT = '#elif defined(__EMSCRIPTEN__)\n#include "arc4random_linux.h"\n\n' + ARC4_ANCHOR
ARC4_MARKER = "__EMSCRIPTEN__"

TICKS_ANCHOR = "        arm/fastinterp/fastinterp_types.h\n"
TICKS_INSERT = TICKS_ANCHOR + "        arm/dynarmic/arm_tick_counts.cpp\n        arm/dynarmic/arm_tick_counts.h\n"
TICKS_MARKER = "arm/fastinterp/fastinterp_types.h\n        arm/dynarmic/arm_tick_counts.cpp"

THREAD_ANCHOR = "void SetCurrentThreadName(const char* name) {\n#ifdef __APPLE__"
THREAD_INSERT = ("void SetCurrentThreadName(const char* name) {\n"
                 "#ifdef __EMSCRIPTEN__\n    (void)name;\n#elif defined(__APPLE__)")
THREAD_MARKER = "#ifdef __EMSCRIPTEN__\n    (void)name;"

GLES_ANCHOR = 'target_compile_definitions(citra_libretro PRIVATE HAVE_LIBRETRO)\n'
GLES_INSERT = GLES_ANCHOR + """
# WebGL2 is OpenGL ES 3: request an OPENGLES3 HW context like Android does,
# instead of a desktop OpenGL 4.3 core-profile context the frontend cannot
# provide (context_reset would fail loading GL functions and never load
# the game).
if(EMSCRIPTEN)
  target_compile_definitions(citra_libretro_common PRIVATE USING_GLES)
  target_compile_definitions(citra_libretro PRIVATE USING_GLES)
endif()
"""
GLES_MARKER = "if(EMSCRIPTEN)\n  target_compile_definitions(citra_libretro_common PRIVATE USING_GLES)"

DEFER_FIELD_ANCHOR = "    bool game_loaded = false;\n"
DEFER_FIELD_INSERT = "    bool game_loaded = false;\n    bool load_deferred = false;\n"
DEFER_FIELD_MARKER = "    bool load_deferred = false;"

DEFER_CTX_ANCHOR = ("    if (!emu_instance->game_loaded) {\n"
                    "        emu_instance->game_loaded = do_load_game();\n"
                    "    } else {")
DEFER_CTX_INSERT = ("    if (!emu_instance->game_loaded) {\n"
                    "#ifdef __EMSCRIPTEN__\n"
                    "        // The web frontend may invoke context_reset before its GL\n"
                    "        // context is current in the Emscripten GL layer; the\n"
                    "        // rasterizer's first GL calls would crash there. Defer\n"
                    "        // the load to the first retro_run (see below).\n"
                    "        emu_instance->load_deferred = true;\n"
                    "#else\n"
                    "        emu_instance->game_loaded = do_load_game();\n"
                    "#endif\n"
                    "    } else {")
DEFER_CTX_MARKER = "        emu_instance->load_deferred = true;"

DEFER_RUN_ANCHOR = ("void retro_run() {\n"
                    "    if (!emu_instance->game_loaded) {")
DEFER_RUN_INSERT = ("void retro_run() {\n"
                    "#ifdef __EMSCRIPTEN__\n"
                    "    if (!emu_instance->game_loaded && emu_instance->load_deferred) {\n"
                    "        // Deferred from context_reset: the HW context is\n"
                    "        // guaranteed current while retro_run executes.\n"
                    "        emu_instance->load_deferred = false;\n"
                    "        emu_instance->game_loaded = do_load_game();\n"
                    "    }\n"
                    "#endif\n"
                    "    if (!emu_instance->game_loaded) {")
DEFER_RUN_MARKER = "    if (!emu_instance->game_loaded && emu_instance->load_deferred) {"

DEFER_FWD_ANCHOR = "CitraLibRetro* emu_instance;\n"
DEFER_FWD_INSERT = ("CitraLibRetro* emu_instance;\n\n"
                    "// Forward declaration: retro_run (above do_load_game's definition)\n"
                    "// performs the deferred load on Emscripten (patch 6).\n"
                    "static bool do_load_game();\n")
DEFER_FWD_MARKER = "static bool do_load_game();"

FCRAM_HELPER_ANCHOR = "class MemorySystem::Impl {"
FCRAM_HELPER_INSERT = """// Web builds run under a strict per-process memory ceiling (iOS kills
// the page when it is exceeded). The 256MB New 3DS FCRAM reservation is
// only needed for New 3DS titles; when the frontend selected Old 3DS
// mode, allocate the 128MB Old 3DS FCRAM instead.
static std::size_t FcramBufferSize() {
#ifdef __EMSCRIPTEN__
    if (!Settings::values.is_new_3ds.GetValue()) {
        return Memory::FCRAM_SIZE;
    }
#endif
    return Memory::FCRAM_N3DS_SIZE;
}

class MemorySystem::Impl {"""
FCRAM_HELPER_MARKER = "static std::size_t FcramBufferSize() {"

FCRAM_ALLOC_ANCHOR = "    std::unique_ptr<u8[]> fcram = std::make_unique<u8[]>(Memory::FCRAM_N3DS_SIZE);"
FCRAM_ALLOC_INSERT = "    std::unique_ptr<u8[]> fcram = std::make_unique<u8[]>(FcramBufferSize());"
FCRAM_ALLOC_MARKER = "std::make_unique<u8[]>(FcramBufferSize())"

PT_INCLUDE_ANCHOR = "#include <boost/serialization/vector.hpp>\n"
PT_INCLUDE_INSERT = PT_INCLUDE_ANCHOR + "#include <boost/serialization/unordered_map.hpp>\n#include <unordered_map>\n"
PT_INCLUDE_MARKER = "#include <boost/serialization/unordered_map.hpp>"

PT_REFS_ANCHOR = ("        std::array<u8*, PAGE_TABLE_NUM_ENTRIES> raw;\n"
                  "        std::array<MemoryRef, PAGE_TABLE_NUM_ENTRIES> refs;\n")
PT_REFS_INSERT = ("        std::array<u8*, PAGE_TABLE_NUM_ENTRIES> raw;\n"
                  "#ifdef __EMSCRIPTEN__\n"
                  "        // Sparse storage: a dense 1M-entry MemoryRef array costs\n"
                  "        // ~40MB per process page table and dozens of processes are\n"
                  "        // created at boot, which exhausts the web memory ceiling.\n"
                  "        // Keep only mapped pages (unmapped pages have a null ref).\n"
                  "        std::unordered_map<VAddr, MemoryRef> refs;\n"
                  "#else\n"
                  "        std::array<MemoryRef, PAGE_TABLE_NUM_ENTRIES> refs;\n"
                  "#endif\n")
PT_REFS_MARKER = "        std::unordered_map<VAddr, MemoryRef> refs;"

PT_ENTRY_ANCHOR = ("            Entry& operator=(MemoryRef value) {\n"
                   "                pointers.raw[idx] = value.GetPtr();\n"
                   "                pointers.refs[idx] = std::move(value);\n"
                   "                return *this;\n"
                   "            }\n")
PT_ENTRY_INSERT = ("            Entry& operator=(MemoryRef value) {\n"
                   "                pointers.raw[idx] = value.GetPtr();\n"
                   "#ifdef __EMSCRIPTEN__\n"
                   "                if (value) {\n"
                   "                    pointers.refs[idx] = std::move(value);\n"
                   "                } else {\n"
                   "                    pointers.refs.erase(idx);\n"
                   "                }\n"
                   "#else\n"
                   "                pointers.refs[idx] = std::move(value);\n"
                   "#endif\n"
                   "                return *this;\n"
                   "            }\n")
PT_ENTRY_MARKER = "                    pointers.refs.erase(idx);"

PT_REF_ANCHOR = ("        const MemoryRef& Ref(std::size_t idx) {\n"
                 "            return refs[idx];\n"
                 "        }\n")
PT_REF_INSERT = ("        const MemoryRef& Ref(std::size_t idx) {\n"
                 "#ifdef __EMSCRIPTEN__\n"
                 "            auto it = refs.find(static_cast<VAddr>(idx));\n"
                 "            if (it != refs.end()) {\n"
                 "                return it->second;\n"
                 "            }\n"
                 "            static const MemoryRef empty_ref{};\n"
                 "            return empty_ref;\n"
                 "#else\n"
                 "            return refs[idx];\n"
                 "#endif\n"
                 "        }\n")
PT_REF_MARKER = "            static const MemoryRef empty_ref{};"

PT_SERIALIZE_ANCHOR = ("        ar & pointers.refs;\n"
                       "        ar & attributes;\n"
                       "        ar & watchpoint_pages_map;\n"
                       "        for (std::size_t i = 0; i < PAGE_TABLE_NUM_ENTRIES; i++) {\n"
                       "            pointers.raw[i] = pointers.refs[i].GetPtr();\n"
                       "        }\n")
PT_SERIALIZE_INSERT = ("        ar & pointers.refs;\n"
                       "        ar & attributes;\n"
                       "        ar & watchpoint_pages_map;\n"
                       "#ifdef __EMSCRIPTEN__\n"
                       "        if (Archive::is_loading::value) {\n"
                       "            pointers.raw.fill(nullptr);\n"
                       "            for (auto& [page_idx, ref] : pointers.refs) {\n"
                       "                pointers.raw[page_idx] = ref.GetPtr();\n"
                       "            }\n"
                       "        }\n"
                       "#else\n"
                       "        for (std::size_t i = 0; i < PAGE_TABLE_NUM_ENTRIES; i++) {\n"
                       "            pointers.raw[i] = pointers.refs[i].GetPtr();\n"
                       "        }\n"
                       "#endif\n")
PT_SERIALIZE_MARKER = "            for (auto& [page_idx, ref] : pointers.refs) {"

PT_CLEAR_ANCHOR = ("    pointers.raw.fill(nullptr);\n"
                   "    pointers.refs.fill(MemoryRef());\n"
                   "    attributes.fill(PageType::Unmapped);\n")
PT_CLEAR_INSERT = ("    pointers.raw.fill(nullptr);\n"
                   "#ifdef __EMSCRIPTEN__\n"
                   "    pointers.refs.clear();\n"
                   "#else\n"
                   "    pointers.refs.fill(MemoryRef());\n"
                   "#endif\n"
                   "    attributes.fill(PageType::Unmapped);\n")
PT_CLEAR_MARKER = "    pointers.refs.clear();"

SS_SIZE_ANCHOR = """size_t retro_serialize_size() {
    auto& system = Core::System::GetInstance();
    if (!system.IsPoweredOn())
        return 0;
"""
SS_SIZE_INSERT = """size_t retro_serialize_size() {
    auto& system = Core::System::GetInstance();
    if (!system.IsPoweredOn())
        return 0;

#ifdef __EMSCRIPTEN__
    // SaveStateBuffer() serializes the entire system into a growing
    // memory stream (FCRAM contents included) and ZSTD-compresses it.
    // RetroArch calls this while setting up a loaded game, and for a
    // real game the transient allocations exceed 1.5GB, which gets the
    // page killed under the iOS memory ceiling at game start. Report
    // savestates as unsupported in web builds instead.
    return 0;
#endif
"""
SS_SIZE_MARKER = "    // SaveStateBuffer() serializes the entire system into a growing"

# 10. Heap checkpoints (diagnostic, Emscripten only). Patch 9 did not
# change the on-device spike (r13 and r14 peaks are byte-identical), so
# the ~1.5GB one-step heap growth at game start is elsewhere. These
# checkpoints report the WASM heap size at load milestones via a
# fire-and-forget fetch() to /heapchk/<stage>/<MB>, which the
# frontend's request log captures in the exported diagnostics (the
# load runs on the page's main thread, so timer-based heap sampling
# starves and cannot observe plateaus). Remove once the culprit is
# found.
HEAPCHK_CORE_HELPER_ANCHOR = """System::ResultStatus System::Load(Frontend::EmuWindow& emu_window, const std::string& filepath,
                                  Frontend::EmuWindow* secondary_window) {"""
HEAPCHK_CORE_HELPER_INSERT = """#ifdef __EMSCRIPTEN__
#include <emscripten.h>
#include <emscripten/heap.h>
static void HeapCheckpoint(const char* heapchk_label) {
    const unsigned heapchk_mb =
        static_cast<unsigned>(emscripten_get_heap_size() / 1048576);
    LOG_CRITICAL(Core, "HEAPCHK {} heap={}MB", heapchk_label, heapchk_mb);
    EM_ASM({
        try {
            fetch('/heapchk/' + UTF8ToString($0) + '/' + $1, { keepalive: true }).catch(
                function() {});
        } catch (e) {
        }
    }, heapchk_label, heapchk_mb);
}
#else
static void HeapCheckpoint(const char*) {}
#endif

System::ResultStatus System::Load(Frontend::EmuWindow& emu_window, const std::string& filepath,
                                  Frontend::EmuWindow* secondary_window) {"""
HEAPCHK_CORE_HELPER_MARKER = "static void HeapCheckpoint(const char* heapchk_label)"

HEAPCHK_C2A_ANCHOR = "    memory = std::make_unique<Memory::MemorySystem>(*this);"
HEAPCHK_C2A_INSERT = """    memory = std::make_unique<Memory::MemorySystem>(*this);
    HeapCheckpoint("C2a-after-memory");"""
HEAPCHK_C2A_MARKER = 'HeapCheckpoint("C2a-after-memory")'

HEAPCHK_C2B_ANCHOR = "    kernel->SetCPUs(cpu_cores);"
HEAPCHK_C2B_INSERT = """    kernel->SetCPUs(cpu_cores);
    HeapCheckpoint("C2b-after-cpu-cores");"""
HEAPCHK_C2B_MARKER = 'HeapCheckpoint("C2b-after-cpu-cores")'

HEAPCHK_C2C_ANCHOR = "    custom_tex_manager = std::make_unique<VideoCore::CustomTexManager>(*this);"
HEAPCHK_C2C_INSERT = """    custom_tex_manager = std::make_unique<VideoCore::CustomTexManager>(*this);
    HeapCheckpoint("C2c-after-services");"""
HEAPCHK_C2C_MARKER = 'HeapCheckpoint("C2c-after-services")'

HEAPCHK_C2D_ANCHOR = "    auto plg_ldr = Service::PLGLDR::GetService(*this);"
HEAPCHK_C2D_INSERT = """    HeapCheckpoint("C2d-after-gpu");
    auto plg_ldr = Service::PLGLDR::GetService(*this);"""
HEAPCHK_C2D_MARKER = 'HeapCheckpoint("C2d-after-gpu")'

HEAPCHK_C2_ANCHOR = "    kernel->UpdateCPUAndMemoryState(program_id, app_mem_mode, app_n3ds_hw_capabilities);"
HEAPCHK_C2_INSERT = """    HeapCheckpoint("C2-after-init");
    kernel->UpdateCPUAndMemoryState(program_id, app_mem_mode, app_n3ds_hw_capabilities);"""
HEAPCHK_C2_MARKER = 'HeapCheckpoint("C2-after-init")'

HEAPCHK_C3_ANCHOR = "    const Loader::ResultStatus load_result{app_loader->Load(process)};"
HEAPCHK_C3_INSERT = """    const Loader::ResultStatus load_result{app_loader->Load(process)};
    HeapCheckpoint("C3-after-apploader-load");"""
HEAPCHK_C3_MARKER = 'HeapCheckpoint("C3-after-apploader-load")'

HEAPCHK_LR_HELPER_ANCHOR = "static bool do_load_game();"
HEAPCHK_LR_HELPER_INSERT = """#ifdef __EMSCRIPTEN__
#include <cstdio>
#include <emscripten.h>
#include <emscripten/heap.h>
static void HeapCheckpointLR(const char* heapchk_label) {
    const unsigned heapchk_mb =
        static_cast<unsigned>(emscripten_get_heap_size() / 1048576);
    char heapchk_msg[96];
    std::snprintf(heapchk_msg, sizeof(heapchk_msg), "%s heap=%uMB", heapchk_label,
                  heapchk_mb);
    LibRetro::DisplayMessage(heapchk_msg);
    EM_ASM({
        try {
            fetch('/heapchk/' + UTF8ToString($0) + '/' + $1, { keepalive: true }).catch(
                function() {});
        } catch (e) {
        }
    }, heapchk_label, heapchk_mb);
}
#endif

static bool do_load_game();"""
HEAPCHK_LR_HELPER_MARKER = "static void HeapCheckpointLR(const char* heapchk_label)"

HEAPCHK_C0_ANCHOR = """bool retro_load_game(const struct retro_game_info* info) {
    LOG_INFO(Frontend, "Starting Azahar RetroArch game...");"""
HEAPCHK_C0_INSERT = """bool retro_load_game(const struct retro_game_info* info) {
    LOG_INFO(Frontend, "Starting Azahar RetroArch game...");
#ifdef __EMSCRIPTEN__
    HeapCheckpointLR("C0-load-game-entry");
#endif"""
HEAPCHK_C0_MARKER = 'HeapCheckpointLR("C0-load-game-entry")'

HEAPCHK_C1_ANCHOR = "static bool do_load_game() {"
HEAPCHK_C1_INSERT = """static bool do_load_game() {
#ifdef __EMSCRIPTEN__
    HeapCheckpointLR("C1-do-load-game-entry");
#endif"""
HEAPCHK_C1_MARKER = 'HeapCheckpointLR("C1-do-load-game-entry")'

HEAPCHK_C4_ANCHOR = "    setup_memory_maps();"
HEAPCHK_C4_INSERT = """    setup_memory_maps();
#ifdef __EMSCRIPTEN__
    HeapCheckpointLR("C4-do-load-game-exit");
#endif"""
HEAPCHK_C4_MARKER = 'HeapCheckpointLR("C4-do-load-game-exit")'

HEAPCHK_C5_ANCHOR = """        emu_instance->game_loaded = do_load_game();
    }
#endif"""
HEAPCHK_C5_INSERT = """        emu_instance->game_loaded = do_load_game();
    }
#endif
#ifdef __EMSCRIPTEN__
    if (emu_instance->game_loaded) {
        static int heapchk_frame = 0;
        ++heapchk_frame;
        if (heapchk_frame == 1) {
            HeapCheckpointLR("C5-run-frame1");
        } else if (heapchk_frame == 2) {
            HeapCheckpointLR("C6-run-frame2");
        } else if (heapchk_frame == 5) {
            HeapCheckpointLR("C7-run-frame5");
        }
    }
#endif"""
HEAPCHK_C5_MARKER = 'HeapCheckpointLR("C5-run-frame1")'

# 12. Shrink the default pthread stack size on Emscripten (THE heap fix).
# The EmulatorJS/RetroArch link sets DEFAULT_PTHREAD_STACK_SIZE to
# 128 MiB (verified in the built core's JS glue:
# __emscripten_thread_init(..., 134217728, ...)), so every pthread
# Azahar creates without an explicit stack size allocates a 128 MiB
# stack from the shared WASM heap: the log backend (1), the FS async
# worker (1), the software-renderer pool (4 on the test device), the
# custom-texture workers (2, lazy), ... The r16/r17 heap beacons
# localized the fatal growth to exactly these creations (services
# +148MB, software renderer +537MB). On iOS the tab is jetsam-killed
# once the heap passes ~2GB. musl exposes the default as the writable
# global __default_stacksize; assigning it during static
# initialization (before RetroArch calls any core entry point, hence
# before any Azahar thread exists) makes every later pthread use the
# small stack. Verified locally with Emscripten 3.1.74 + node: with
# the assignment first, a created thread causes zero heap growth,
# vs ~+117MB without it. 4 MiB is 32x the native musl default and
# ample for Azahar's worker pools (rendering/FS/texture decode).
PTHREAD_STACK_ANCHOR = "CitraLibRetro* emu_instance;"
PTHREAD_STACK_INSERT = """CitraLibRetro* emu_instance;

#ifdef __EMSCRIPTEN__
#include <stddef.h>
// musl's writable default pthread stack size (see patch note above).
extern "C" size_t __default_stacksize;
namespace {
// Runs during module static initialization, before any core entry
// point is called and before Azahar creates any thread.
[[maybe_unused]] const bool shrink_default_pthread_stack = [] {
    __default_stacksize = 4 * 1024 * 1024;
    return true;
}();
} // namespace
#endif"""
PTHREAD_STACK_MARKER = "shrink_default_pthread_stack"

# 11. Heap beacons inside GPU construction (diagnostic, temporary).
# The patch-10 beacons localized the +~537MB growth to the window
# between "after services" (884MB) and "after GPU" (1421MB), i.e.
# VideoCore::GPU construction. These beacons bracket PicaCore and
# RendererSoftware construction to narrow it further.
HEAPCHK_PICA_HELPER_ANCHOR = """PicaCore::PicaCore(Memory::MemorySystem& memory_, std::shared_ptr<DebugContext> debug_context_)
    : memory{memory_}, debug_context{std::move(debug_context_)},
      geometry_pipeline{regs.internal, gs_unit, gs_setup},
      shader_engine{CreateEngine(Settings::values.use_shader_jit.GetValue())} {
    InitializeRegs();"""
HEAPCHK_PICA_HELPER_INSERT = """#ifdef __EMSCRIPTEN__
#include <emscripten.h>
#include <emscripten/heap.h>
static void HeapBeaconPica(const char* heapchk_label) {
    const unsigned heapchk_mb =
        static_cast<unsigned>(emscripten_get_heap_size() / 1048576);
    EM_ASM({
        try {
            fetch('/heapchk/' + UTF8ToString($0) + '/' + $1, { keepalive: true }).catch(
                function() {});
        } catch (e) {
        }
    }, heapchk_label, heapchk_mb);
}
#endif

PicaCore::PicaCore(Memory::MemorySystem& memory_, std::shared_ptr<DebugContext> debug_context_)
    : memory{memory_}, debug_context{std::move(debug_context_)},
      geometry_pipeline{regs.internal, gs_unit, gs_setup},
      shader_engine{CreateEngine(Settings::values.use_shader_jit.GetValue())} {
#ifdef __EMSCRIPTEN__
    HeapBeaconPica("C2d0-pica-members-done");
#endif
    InitializeRegs();"""
HEAPCHK_PICA_HELPER_MARKER = "static void HeapBeaconPica(const char* heapchk_label)"

HEAPCHK_PICA_EXIT_ANCHOR = """    primitive_assembler.Reconfigure(PipelineRegs::TriangleTopology::List);
}"""
HEAPCHK_PICA_EXIT_INSERT = """    primitive_assembler.Reconfigure(PipelineRegs::TriangleTopology::List);
#ifdef __EMSCRIPTEN__
    HeapBeaconPica("C2d1-after-pica");
#endif
}"""
HEAPCHK_PICA_EXIT_MARKER = 'HeapBeaconPica("C2d1-after-pica")'

HEAPCHK_SW_HELPER_ANCHOR = "namespace SwRenderer {"
HEAPCHK_SW_HELPER_INSERT = """namespace SwRenderer {

#ifdef __EMSCRIPTEN__
#include <emscripten.h>
#include <emscripten/heap.h>
static void HeapBeaconSW(const char* heapchk_label) {
    const unsigned heapchk_mb =
        static_cast<unsigned>(emscripten_get_heap_size() / 1048576);
    EM_ASM({
        try {
            fetch('/heapchk/' + UTF8ToString($0) + '/' + $1, { keepalive: true }).catch(
                function() {});
        } catch (e) {
        }
    }, heapchk_label, heapchk_mb);
}
#endif"""
HEAPCHK_SW_HELPER_MARKER = "static void HeapBeaconSW(const char* heapchk_label)"

HEAPCHK_SW_CTOR_ANCHOR = "      rasterizer{memory, pica} {}"
HEAPCHK_SW_CTOR_INSERT = """      rasterizer{memory, pica} {
#ifdef __EMSCRIPTEN__
    HeapBeaconSW("C2d2-after-sw-renderer");
#endif
}"""
HEAPCHK_SW_CTOR_MARKER = 'HeapBeaconSW("C2d2-after-sw-renderer")'


# 13. WebGL2 shader compatibility (see the module docstring).
GLSL_ADAPT_ANCHOR = ("GLuint LoadShader(std::string_view source, GLenum type, const std::string& debug_name) {\n"
                     "    std::string preamble;")
GLSL_ADAPT_INSERT = r"""#ifdef __EMSCRIPTEN__
// Rewrites a generated shader source for WebGL2 (GLSL ES 3.00):
//  - The PICA LUTs are samplerBuffer texture buffers on desktop; here
//    they become regular 2D textures packed 4096 texels per row (the
//    textures are allocated and uploaded by RasterizerOpenGL), so the
//    declarations and texelFetch calls are rewritten to the 2D form.
//  - "binding = N" / "set = N" items are stripped from layout(...)
//    qualifier lists; ES 3.00 does not know them. The bindings are
//    assigned from the API side after linking (see LoadProgram).
//  - "location = N" items are stripped where ES 3.00 forbids them:
//    on uniform declarations and on varyings (vertex outputs and
//    fragment inputs). Attribute locations (vertex inputs) and
//    fragment output locations stay.
//  - Default-precision statements for samplerBuffer / uimage2D (types
//    ES 3.00 does not have) are retargeted to sampler2D / dropped.
//  - gl_PerVertex block redeclarations are dropped; ES 3.00 does
//    not allow them.
//  - fma() (ES 3.10) is defined as a multiply-add macro.
//  - The whole-word varying name "texcoord" is renamed to
//    "tex_coord": desktop GLSL matches the fullscreen-triangle
//    output to the blit fragment inputs by layout location, but
//    ES 3.00 matches varyings by name.
// Only the exact shapes the shader generators emit are handled.
static std::string AdaptShaderSourceForWebGL(std::string_view source_view, bool is_fragment) {
    std::string source{source_view};

    static constexpr std::array<const char*, 3> lut_names{
        "texture_buffer_lut_lf", "texture_buffer_lut_rg", "texture_buffer_lut_rgba"};
    for (const char* name : lut_names) {
        const std::string decl_from = std::string{"uniform samplerBuffer "} + name;
        const std::string decl_to = std::string{"uniform sampler2D "} + name;
        for (std::size_t pos = 0; (pos = source.find(decl_from, pos)) != std::string::npos;) {
            source.replace(pos, decl_from.size(), decl_to);
            pos += decl_to.size();
        }
        const std::string fetch_prefix = std::string{"texelFetch("} + name + ", ";
        std::size_t search = 0;
        while ((search = source.find(fetch_prefix, search)) != std::string::npos) {
            const std::size_t expr_begin = search + fetch_prefix.size();
            std::size_t depth = 1;
            std::size_t cursor = expr_begin;
            while (cursor < source.size() && depth > 0) {
                if (source[cursor] == '(') {
                    ++depth;
                } else if (source[cursor] == ')') {
                    --depth;
                }
                ++cursor;
            }
            if (depth != 0) {
                break;
            }
            const std::string expr = source.substr(expr_begin, cursor - 1 - expr_begin);
            const std::string replacement = fetch_prefix + "ivec2((" + expr + ") % 4096, (" + expr +
                                            ") / 4096), 0)";
            source.replace(search, cursor - search, replacement);
            search += replacement.size();
        }
    }

    // The generated fragment shader declares default precisions for
    // samplerBuffer and uimage2D, types ES 3.00 does not have; the
    // LUT samplers are sampler2D here, so retarget that line and drop
    // the image one.
    const auto replace_all = [&source](const char* from, const char* to) {
        const std::string from_str{from};
        const std::string to_str{to};
        for (std::size_t pos = 0; (pos = source.find(from_str, pos)) != std::string::npos;) {
            source.replace(pos, from_str.size(), to_str);
            pos += to_str.size();
        }
    };
    replace_all("precision highp samplerBuffer;", "precision highp sampler2D;");
    replace_all("precision mediump samplerBuffer;", "precision mediump sampler2D;");
    replace_all("precision highp uimage2D;", "");
    replace_all("precision mediump uimage2D;", "");

    // GLSL ES 3.00 does not allow redeclaring the gl_PerVertex block
    // (the fullscreen-triangle helper shader does); drop the block.
    for (std::size_t pos = 0; (pos = source.find("gl_PerVertex", pos)) != std::string::npos;) {
        std::size_t begin = pos;
        if (begin >= 4 && source.compare(begin - 4, 4, "out ") == 0) {
            begin -= 4;
        } else if (begin >= 3 && source.compare(begin - 3, 3, "in ") == 0) {
            begin -= 3;
        }
        const std::size_t end = source.find("};", pos);
        if (end == std::string::npos) {
            break;
        }
        source.erase(begin, end + 2 - begin);
        pos = begin;
    }

    // Rename the whole-word varying "texcoord" to "tex_coord"
    // (see the header comment); texcoord0/1/2 are untouched.
    for (std::size_t pos = 0; (pos = source.find("texcoord", pos)) != std::string::npos;) {
        const bool prev_ok =
            pos == 0 || !(std::isalnum(static_cast<unsigned char>(source[pos - 1])) ||
                          source[pos - 1] == '_');
        const std::size_t after = pos + 8;
        const bool next_ok =
            after >= source.size() ||
            !(std::isalnum(static_cast<unsigned char>(source[after])) || source[after] == '_');
        if (prev_ok && next_ok) {
            source.replace(pos, 8, "tex_coord");
            pos += 9;
        } else {
            pos = after;
        }
    }

    // fma() is GLSL ES 3.10; expand it to a multiply-add.
    if (source.find("fma(") != std::string::npos) {
        source = "#define fma(a, b, c) ((a) * (b) + (c))\n" + source;
    }

    const auto is_ident_char = [](char c) {
        return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
               c == '_';
    };
    std::string out;
    out.reserve(source.size());
    std::size_t i = 0;
    while (i < source.size()) {
        if (source.compare(i, 6, "layout") == 0 && (i == 0 || !is_ident_char(source[i - 1]))) {
            std::size_t open = i + 6;
            while (open < source.size() && (source[open] == ' ' || source[open] == '\t')) {
                ++open;
            }
            if (open < source.size() && source[open] == '(') {
                std::size_t close = open + 1;
                while (close < source.size() && source[close] != ')') {
                    ++close;
                }
                if (close < source.size()) {
                    // ES 3.00 also lacks layout(location = N) for
                    // uniforms (an ES 3.10 feature) that the helper
                    // shaders use to pin uniform locations; drop
                    // location items when the qualifier list belongs
                    // to a uniform declaration (locations then follow
                    // declaration order).
                    std::size_t decl = close + 1;
                    while (decl < source.size() &&
                           (source[decl] == ' ' || source[decl] == '\t')) {
                        ++decl;
                    }
                    // Skip interpolation qualifiers to find the
                    // declaration keyword.
                    const auto match_keyword = [&](std::size_t pos, const char* keyword) {
                        const std::size_t len = std::char_traits<char>::length(keyword);
                        return source.compare(pos, len, keyword) == 0 &&
                               (pos + len >= source.size() ||
                                !is_ident_char(source[pos + len]));
                    };
                    for (const char* qualifier : {"flat", "smooth", "centroid", "invariant"}) {
                        if (match_keyword(decl, qualifier)) {
                            decl += std::char_traits<char>::length(qualifier);
                            while (decl < source.size() &&
                                   (source[decl] == ' ' || source[decl] == '\t')) {
                                ++decl;
                            }
                            break;
                        }
                    }
                    const bool is_uniform = match_keyword(decl, "uniform");
                    // ES 3.00 also lacks layout(location = N) on
                    // varyings (vertex outputs / fragment inputs);
                    // the helper shaders pin those locations, so drop
                    // them and let the linker match by name.
                    const bool is_varying =
                        (is_fragment && match_keyword(decl, "in")) ||
                        (!is_fragment && match_keyword(decl, "out"));
                    std::vector<std::string> kept;
                    std::size_t item_begin = open + 1;
                    for (std::size_t k = open + 1; k <= close; ++k) {
                        if (k == close || source[k] == ',') {
                            std::string item = source.substr(item_begin, k - item_begin);
                            const std::size_t b = item.find_first_not_of(" \t");
                            const std::size_t e = item.find_last_not_of(" \t");
                            item = (b == std::string::npos) ? std::string{}
                                                            : item.substr(b, e - b + 1);
                            if (!item.empty() && item.rfind("binding", 0) != 0 &&
                                item.rfind("set", 0) != 0 &&
                                !((is_uniform || is_varying) && item.rfind("location", 0) == 0)) {
                                kept.push_back(item);
                            }
                            item_begin = k + 1;
                        }
                    }
                    if (!kept.empty()) {
                        out += "layout (";
                        for (std::size_t k = 0; k < kept.size(); ++k) {
                            if (k != 0) {
                                out += ", ";
                            }
                            out += kept[k];
                        }
                        out += ")";
                    }
                    i = close + 1;
                    if (kept.empty() && i < source.size() && source[i] == ' ') {
                        ++i;
                    }
                    continue;
                }
            }
        }
        out += source[i];
        ++i;
    }
    return out;
}
#endif

GLuint LoadShader(std::string_view source, GLenum type, const std::string& debug_name) {
#ifdef __EMSCRIPTEN__
    // WebGL2 speaks GLSL ES 3.00 only; rewrite the generated source
    // (layout bindings, LUT texture buffers) before compiling.
    const std::string webgl_source =
        AdaptShaderSourceForWebGL(source, type == GL_FRAGMENT_SHADER);
    source = webgl_source;
#endif
    std::string preamble;"""
GLSL_ADAPT_MARKER = "AdaptShaderSourceForWebGL"

GLSL_PREAMBLE_ANCHOR = '#endif // defined(GL_EXT_clip_cull_distance)\n)";\n    } else {'
GLSL_PREAMBLE_INSERT = r"""#endif // defined(GL_EXT_clip_cull_distance)
)";
#ifdef __EMSCRIPTEN__
        // WebGL2 accepts GLSL ES 3.00 only. The ES 3.1 extension
        // enables in the preamble above are inert under WebGL2 (the
        // extensions do not exist there), so a bare 3.00 header is
        // equivalent.
        preamble = "#version 300 es\n";
        if (type == GL_FRAGMENT_SHADER) {
            // GLSL ES fragment shaders have no default float/int
            // precision; several helper shaders rely on the
            // desktop default. Shaders that declare their own
            // precision simply override this.
            preamble += "precision highp float;\nprecision highp int;\n";
        }
#endif
    } else {"""
GLSL_PREAMBLE_MARKER = 'preamble = "#version 300 es\\n";'

GLSL_LINK_ANCHOR = """    for (GLuint shader : shaders) {
        if (shader != 0) {
            glDetachShader(program_id, shader);
        }
    }

    return program_id;
}"""
GLSL_LINK_INSERT = r"""    for (GLuint shader : shaders) {
        if (shader != 0) {
            glDetachShader(program_id, shader);
        }
    }

#ifdef __EMSCRIPTEN__
    if (result == GL_TRUE && !separable_program) {
        // GLSL ES 3.00 has no layout(binding = N) (stripped from the
        // shader sources in LoadShader); assign the bindings the
        // generators declared, from the API side, using the same
        // numbers: samplers tex0..2 -> units 0..2, the LUT textures
        // -> 3..5, tex_normal -> 6, tex_color -> 7; uniform blocks
        // vs_pica_data/vs_data/fs_data -> 0/1/2 (matching the
        // rasterizer's glBindBufferRange points).
        struct NamedBinding {
            const char* name;
            GLint index;
        };
        static constexpr std::array<NamedBinding, 8> sampler_units{{
            {"tex0", 0},
            {"tex1", 1},
            {"tex2", 2},
            {"texture_buffer_lut_lf", 3},
            {"texture_buffer_lut_rg", 4},
            {"texture_buffer_lut_rgba", 5},
            {"tex_normal", 6},
            {"tex_color", 7},
        }};
        static constexpr std::array<NamedBinding, 3> uniform_blocks{{
            {"vs_pica_data", 0},
            {"vs_data", 1},
            {"fs_data", 2},
        }};
        GLint previous_program = 0;
        glGetIntegerv(GL_CURRENT_PROGRAM, &previous_program);
        glUseProgram(program_id);
        for (const auto& binding : sampler_units) {
            const GLint location = glGetUniformLocation(program_id, binding.name);
            if (location >= 0) {
                glUniform1i(location, binding.index);
            }
        }
        for (const auto& binding : uniform_blocks) {
            const GLuint index = glGetUniformBlockIndex(program_id, binding.name);
            if (index != GL_INVALID_INDEX) {
                glUniformBlockBinding(program_id, index, static_cast<GLuint>(binding.index));
            }
        }
        glUseProgram(static_cast<GLuint>(previous_program));
    }
#endif

    return program_id;
}"""
GLSL_LINK_MARKER = "assign the bindings the"

# 14. Mouse tracker attribute guard (see the module docstring).
MOUSE_ANCHOR = """    auto positionVariable = (GLuint)glGetAttribLocation(shader.handle, "position");
    glEnableVertexAttribArray(positionVariable);

    glVertexAttribPointer(positionVariable, 2, GL_FLOAT, GL_FALSE, 0, 0);"""
MOUSE_INSERT = """    // When the shader failed to compile, the location is -1 and the
    // (GLuint)-1 index makes Emscripten's GL layer throw instead of
    // raising a GL error; skip the attribute setup in that case.
    const GLint position_location = glGetAttribLocation(shader.handle, "position");
    if (position_location >= 0) {
        const auto positionVariable = static_cast<GLuint>(position_location);
        glEnableVertexAttribArray(positionVariable);

        glVertexAttribPointer(positionVariable, 2, GL_FLOAT, GL_FALSE, 0, 0);
    }"""
MOUSE_MARKER = "const GLint position_location = glGetAttribLocation"

# 15. No geometry shaders on Emscripten (see the module docstring).
GS_ANCHOR = "        const bool use_geometry_shader = !config.state.lighting_disable;"
GS_INSERT = """#ifdef __EMSCRIPTEN__
        // WebGL2 has no geometry shaders; always use the direct
        // vertex->fragment interface (the path taken when lighting
        // is disabled).
        const bool use_geometry_shader = false;
#else
        const bool use_geometry_shader = !config.state.lighting_disable;
#endif"""
GS_MARKER = "        const bool use_geometry_shader = false;"

# 16. LUT textures instead of texture buffers (see the module docstring).
LUT_CTOR_ANCHOR = """    state.Apply();
    glActiveTexture(TextureUnits::TextureBufferLUT_LF.Enum());
    glTexBuffer(GL_TEXTURE_BUFFER, GL_RG32F, texture_lf_buffer.GetHandle());
    glActiveTexture(TextureUnits::TextureBufferLUT_RG.Enum());
    glTexBuffer(GL_TEXTURE_BUFFER, GL_RG32F, texture_buffer.GetHandle());
    glActiveTexture(TextureUnits::TextureBufferLUT_RGBA.Enum());
    glTexBuffer(GL_TEXTURE_BUFFER, GL_RGBA32F, texture_buffer.GetHandle());"""
LUT_CTOR_INSERT = """    state.Apply();
#ifdef __EMSCRIPTEN__
    // WebGL2 has no texture buffers: allocate the LUTs as regular 2D
    // float textures (4096 texels per row, matching the shader source
    // rewrite in gl_shader_util.cpp). state.Apply() above bound the
    // handles as GL_TEXTURE_2D at units 3-5 (see gl_state.cpp); the
    // Sync functions upload the staged LUT data into them.
    const auto allocate_lut_texture = [](GLenum internal_format, GLenum format) {
        glTexImage2D(GL_TEXTURE_2D, 0, internal_format, 4096, 64, 0, format, GL_FLOAT, nullptr);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    };
    glActiveTexture(TextureUnits::TextureBufferLUT_LF.Enum());
    allocate_lut_texture(GL_RG32F, GL_RG);
    glActiveTexture(TextureUnits::TextureBufferLUT_RG.Enum());
    allocate_lut_texture(GL_RG32F, GL_RG);
    glActiveTexture(TextureUnits::TextureBufferLUT_RGBA.Enum());
    allocate_lut_texture(GL_RGBA32F, GL_RGBA);
#else
    glActiveTexture(TextureUnits::TextureBufferLUT_LF.Enum());
    glTexBuffer(GL_TEXTURE_BUFFER, GL_RG32F, texture_lf_buffer.GetHandle());
    glActiveTexture(TextureUnits::TextureBufferLUT_RG.Enum());
    glTexBuffer(GL_TEXTURE_BUFFER, GL_RG32F, texture_buffer.GetHandle());
    glActiveTexture(TextureUnits::TextureBufferLUT_RGBA.Enum());
    glTexBuffer(GL_TEXTURE_BUFFER, GL_RGBA32F, texture_buffer.GetHandle());
#endif"""
LUT_CTOR_MARKER = "allocate_lut_texture"

LUT_HELPER_ANCHOR = "void RasterizerOpenGL::SyncAndUploadLUTsLF() {"
LUT_HELPER_INSERT = r"""#ifdef __EMSCRIPTEN__
// Uploads staged LUT texels into one of the 2D LUT textures that
// replace the desktop texture buffers in WebGL2 builds (allocated in
// the constructor). Texels are packed 4096 per row, matching the
// shader source rewrite in gl_shader_util.cpp. The texture is bound
// at its own tracked unit, so the OpenGL state cache stays
// consistent, and the previously active unit is restored.
static void UploadLUTTexture(GLenum texture_unit, GLenum format, const u8* data,
                             std::size_t texel_offset, std::size_t texel_count) {
    constexpr std::size_t row_width = 4096;
    const std::size_t texel_bytes =
        (format == GL_RGBA) ? sizeof(Common::Vec4f) : sizeof(Common::Vec2f);
    GLint previous_unit = 0;
    glGetIntegerv(GL_ACTIVE_TEXTURE, &previous_unit);
    glActiveTexture(texture_unit);
    std::size_t remaining = texel_count;
    std::size_t position = texel_offset;
    const u8* cursor = data + texel_offset * texel_bytes;
    while (remaining > 0) {
        const std::size_t chunk = std::min(remaining, row_width - (position % row_width));
        glTexSubImage2D(GL_TEXTURE_2D, 0, static_cast<GLint>(position % row_width),
                        static_cast<GLint>(position / row_width), static_cast<GLsizei>(chunk), 1,
                        format, GL_FLOAT, cursor);
        cursor += chunk * texel_bytes;
        position += chunk;
        remaining -= chunk;
    }
    glActiveTexture(static_cast<GLenum>(previous_unit));
}
#endif

void RasterizerOpenGL::SyncAndUploadLUTsLF() {"""
LUT_HELPER_MARKER = "static void UploadLUTTexture"

LUT_LF_HEAD_ANCHOR = """    std::size_t bytes_used = 0;
    glBindBuffer(GL_TEXTURE_BUFFER, texture_lf_buffer.GetHandle());
    const auto [buffer, offset, invalidate] =
        texture_lf_buffer.Map(max_size, sizeof(Common::Vec4f));"""
LUT_LF_HEAD_INSERT = """    std::size_t bytes_used = 0;
#ifdef __EMSCRIPTEN__
    // WebGL2 has no texture buffers: stage the data in a persistent
    // client-side ring buffer with the same layout and offset
    // semantics as the desktop stream buffer (wrapping forces a full
    // re-sync, like the desktop invalidate) and upload the written
    // range into the LF LUT texture at the end of this function.
    static std::vector<u8> lut_staging;
    static std::size_t lut_cursor = 0;
    if (lut_staging.empty()) {
        lut_staging.resize(2 * 1024 * 1024);
    }
    if (lut_cursor + max_size > lut_staging.size()) {
        lut_cursor = 0;
    }
    u8* const buffer = lut_staging.data() + lut_cursor;
    const std::size_t offset = lut_cursor;
    const bool invalidate = lut_cursor == 0;
#else
    glBindBuffer(GL_TEXTURE_BUFFER, texture_lf_buffer.GetHandle());
    const auto [buffer, offset, invalidate] =
        texture_lf_buffer.Map(max_size, sizeof(Common::Vec4f));
#endif"""
LUT_LF_HEAD_MARKER = "    u8* const buffer = lut_staging.data() + lut_cursor;\n    const std::size_t offset = lut_cursor;\n    const bool invalidate = lut_cursor == 0;\n#else\n    glBindBuffer(GL_TEXTURE_BUFFER, texture_lf_buffer.GetHandle());"

LUT_LF_TAIL_ANCHOR = "    texture_lf_buffer.Unmap(bytes_used);\n}"
LUT_LF_TAIL_INSERT = """#ifdef __EMSCRIPTEN__
    UploadLUTTexture(TextureUnits::TextureBufferLUT_LF.Enum(), GL_RG, lut_staging.data(),
                     offset / sizeof(Common::Vec2f), bytes_used / sizeof(Common::Vec2f));
    lut_cursor = offset + bytes_used;
#else
    texture_lf_buffer.Unmap(bytes_used);
#endif
}"""
LUT_LF_TAIL_MARKER = "    lut_cursor = offset + bytes_used;\n#else\n    texture_lf_buffer.Unmap(bytes_used);"

LUT_MAIN_HEAD_ANCHOR = """    std::size_t bytes_used = 0;
    glBindBuffer(GL_TEXTURE_BUFFER, texture_buffer.GetHandle());
    const auto [buffer, offset, invalidate] = texture_buffer.Map(max_size, sizeof(Common::Vec4f));"""
LUT_MAIN_HEAD_INSERT = """    std::size_t bytes_used = 0;
#ifdef __EMSCRIPTEN__
    // Same staging scheme as SyncAndUploadLUTsLF (see there). This
    // buffer feeds two textures: the RG view (proctex value LUTs)
    // and the RGBA view (proctex color LUTs) of the same bytes.
    static std::vector<u8> lut_staging;
    static std::size_t lut_cursor = 0;
    if (lut_staging.empty()) {
        lut_staging.resize(2 * 1024 * 1024);
    }
    if (lut_cursor + max_size > lut_staging.size()) {
        lut_cursor = 0;
    }
    u8* const buffer = lut_staging.data() + lut_cursor;
    const std::size_t offset = lut_cursor;
    const bool invalidate = lut_cursor == 0;
#else
    glBindBuffer(GL_TEXTURE_BUFFER, texture_buffer.GetHandle());
    const auto [buffer, offset, invalidate] = texture_buffer.Map(max_size, sizeof(Common::Vec4f));
#endif"""
LUT_MAIN_HEAD_MARKER = "    u8* const buffer = lut_staging.data() + lut_cursor;\n    const std::size_t offset = lut_cursor;\n    const bool invalidate = lut_cursor == 0;\n#else\n    glBindBuffer(GL_TEXTURE_BUFFER, texture_buffer.GetHandle());"

LUT_MAIN_TAIL_ANCHOR = "    texture_buffer.Unmap(bytes_used);\n}"
LUT_MAIN_TAIL_INSERT = """#ifdef __EMSCRIPTEN__
    UploadLUTTexture(TextureUnits::TextureBufferLUT_RG.Enum(), GL_RG, lut_staging.data(),
                     offset / sizeof(Common::Vec2f), bytes_used / sizeof(Common::Vec2f));
    UploadLUTTexture(TextureUnits::TextureBufferLUT_RGBA.Enum(), GL_RGBA, lut_staging.data(),
                     offset / sizeof(Common::Vec4f), bytes_used / sizeof(Common::Vec4f));
    lut_cursor = offset + bytes_used;
#else
    texture_buffer.Unmap(bytes_used);
#endif
}"""
LUT_MAIN_TAIL_MARKER = "    lut_cursor = offset + bytes_used;\n#else\n    texture_buffer.Unmap(bytes_used);"

# 17. Bind the LUT textures as GL_TEXTURE_2D on Emscripten.
LUT_STATE_LF_ANCHOR = "        glBindTexture(GL_TEXTURE_BUFFER, texture_buffer_lut_lf.texture_buffer);"
LUT_STATE_LF_INSERT = """#ifdef __EMSCRIPTEN__
        glBindTexture(GL_TEXTURE_2D, texture_buffer_lut_lf.texture_buffer);
#else
        glBindTexture(GL_TEXTURE_BUFFER, texture_buffer_lut_lf.texture_buffer);
#endif"""
LUT_STATE_LF_MARKER = "        glBindTexture(GL_TEXTURE_2D, texture_buffer_lut_lf.texture_buffer);"

LUT_STATE_RG_ANCHOR = "        glBindTexture(GL_TEXTURE_BUFFER, texture_buffer_lut_rg.texture_buffer);"
LUT_STATE_RG_INSERT = """#ifdef __EMSCRIPTEN__
        glBindTexture(GL_TEXTURE_2D, texture_buffer_lut_rg.texture_buffer);
#else
        glBindTexture(GL_TEXTURE_BUFFER, texture_buffer_lut_rg.texture_buffer);
#endif"""
LUT_STATE_RG_MARKER = "        glBindTexture(GL_TEXTURE_2D, texture_buffer_lut_rg.texture_buffer);"

LUT_STATE_RGBA_ANCHOR = "        glBindTexture(GL_TEXTURE_BUFFER, texture_buffer_lut_rgba.texture_buffer);"
LUT_STATE_RGBA_INSERT = """#ifdef __EMSCRIPTEN__
        glBindTexture(GL_TEXTURE_2D, texture_buffer_lut_rgba.texture_buffer);
#else
        glBindTexture(GL_TEXTURE_BUFFER, texture_buffer_lut_rgba.texture_buffer);
#endif"""
LUT_STATE_RGBA_MARKER = "        glBindTexture(GL_TEXTURE_2D, texture_buffer_lut_rgba.texture_buffer);"

# 18a. No sample shading on Emscripten (ES 3.1; the glad pointer is
# invalid under WebGL2 and calling it traps).
SAMPLE_SHADING_ANCHOR = """    glEnable(GL_BLEND);

    glEnable(GL_MULTISAMPLE);
    glEnable(GL_SAMPLE_SHADING);
    glMinSampleShading(1.0f);
}"""
SAMPLE_SHADING_INSERT = """    glEnable(GL_BLEND);

#ifndef __EMSCRIPTEN__
    // Sample shading is OpenGL ES 3.1; WebGL2 does not provide
    // GL_SAMPLE_SHADING / glMinSampleShading (the loaded function
    // pointer is invalid and calling it traps), and multisampling
    // is not an enable in ES.
    glEnable(GL_MULTISAMPLE);
    glEnable(GL_SAMPLE_SHADING);
    glMinSampleShading(1.0f);
#endif
}"""
SAMPLE_SHADING_MARKER = "Sample shading is OpenGL ES 3.1; WebGL2 does not provide"

# 18b. glProgramUniform* is ES 3.1. Route the blit helper's uniform
# sets through helpers that bind + glUniform on Emscripten.
BLIT_HELPERS_ANCHOR = "OGLProgram CreateProgram(std::string_view frag, std::string_view debug_name) {"
BLIT_HELPERS_INSERT = """// glProgramUniform* is OpenGL ES 3.1 and does not exist in WebGL2
// (the loaded function pointer is invalid and calling it traps).
// On Emscripten, bind the program and set the uniform the ES 3.00
// way instead, restoring the previous binding afterwards so the
// OpenGLState tracker is never desynced.
static void SetProgramUniform2f(GLuint program, GLint location, GLfloat x, GLfloat y) {
#ifdef __EMSCRIPTEN__
    GLint previous = 0;
    glGetIntegerv(GL_CURRENT_PROGRAM, &previous);
    glUseProgram(program);
    glUniform2f(location, x, y);
    glUseProgram(static_cast<GLuint>(previous));
#else
    glProgramUniform2f(program, location, x, y);
#endif
}

static void SetProgramUniform1f(GLuint program, GLint location, GLfloat x) {
#ifdef __EMSCRIPTEN__
    GLint previous = 0;
    glGetIntegerv(GL_CURRENT_PROGRAM, &previous);
    glUseProgram(program);
    glUniform1f(location, x);
    glUseProgram(static_cast<GLuint>(previous));
#else
    glProgramUniform1f(program, location, x);
#endif
}

OGLProgram CreateProgram(std::string_view frag, std::string_view debug_name) {"""
BLIT_HELPERS_MARKER = "static void SetProgramUniform2f"

BLIT_CREATE_ANCHOR = """    glProgramUniform2f(program.handle, 0, 1.f, 1.f);
    glProgramUniform2f(program.handle, 1, 0.f, 0.f);"""
BLIT_CREATE_INSERT = """    SetProgramUniform2f(program.handle, 0, 1.f, 1.f);
    SetProgramUniform2f(program.handle, 1, 0.f, 0.f);"""
BLIT_CREATE_MARKER = "SetProgramUniform2f(program.handle, 0, 1.f, 1.f);"

BLIT_XBRZ_ANCHOR = "    glProgramUniform1f(xbrz_program.handle, 2, static_cast<GLfloat>(surface.res_scale));"
BLIT_XBRZ_INSERT = "    SetProgramUniform1f(xbrz_program.handle, 2, static_cast<GLfloat>(surface.res_scale));"
BLIT_XBRZ_MARKER = "SetProgramUniform1f(xbrz_program.handle, 2"

BLIT_SETPARAMS_ANCHOR = """    glProgramUniform2f(
        program.handle, 0,
        static_cast<float>(src_rect.right - src_rect.left) / static_cast<float>(src_extent.width),
        static_cast<float>(src_rect.top - src_rect.bottom) / static_cast<float>(src_extent.height));
    glProgramUniform2f(program.handle, 1,
                       static_cast<float>(src_rect.left) / static_cast<float>(src_extent.width),
                       static_cast<float>(src_rect.bottom) / static_cast<float>(src_extent.height));"""
BLIT_SETPARAMS_INSERT = """    SetProgramUniform2f(
        program.handle, 0,
        static_cast<float>(src_rect.right - src_rect.left) / static_cast<float>(src_extent.width),
        static_cast<float>(src_rect.top - src_rect.bottom) / static_cast<float>(src_extent.height));
    SetProgramUniform2f(program.handle, 1,
                          static_cast<float>(src_rect.left) / static_cast<float>(src_extent.width),
                          static_cast<float>(src_rect.bottom) / static_cast<float>(src_extent.height));"""
BLIT_SETPARAMS_MARKER = "SetProgramUniform2f(\n        program.handle, 0,"

# 19. glObjectLabel is KHR_debug, not WebGL2; its pointer is invalid
# and the call traps on the first surface allocation.
OBJECT_LABEL_ANCHOR = """    if (!debug_name.empty()) {
        glObjectLabel(GL_TEXTURE, texture.handle, debug_name.size(), debug_name.data());
    }"""
OBJECT_LABEL_INSERT = """    if (!debug_name.empty()) {
#ifndef __EMSCRIPTEN__
        // glObjectLabel (KHR_debug) does not exist in WebGL2; the
        // loaded function pointer is invalid and calling it traps.
        glObjectLabel(GL_TEXTURE, texture.handle, debug_name.size(), debug_name.data());
#endif
    }"""
OBJECT_LABEL_MARKER = "glObjectLabel (KHR_debug) does not exist in WebGL2"

# 20. Shader compile/link failure beacons (diagnostic, temporary;
# remove with patches 10-11). Same fetch-beacon channel as the heap
# checkpoints; the frontend records them in the diagnostics export.
SHADER_BEACON_INCLUDE_ANCHOR = "#include <glad/glad.h>"
SHADER_BEACON_INCLUDE_INSERT = """#include <glad/glad.h>
#ifdef __EMSCRIPTEN__
#include <emscripten.h>
#endif"""
SHADER_BEACON_INCLUDE_MARKER = "#include <emscripten.h>"

SHADER_FAIL_ANCHOR = "    glGetShaderiv(shader_id, GL_COMPILE_STATUS, &result);"
SHADER_FAIL_INSERT = """    glGetShaderiv(shader_id, GL_COMPILE_STATUS, &result);
#ifdef __EMSCRIPTEN__
    if (result == GL_FALSE) {
        std::string beacon_name = "SHADERFAIL-" + std::to_string(static_cast<int>(type)) + "-";
        for (char c : debug_name) {
            beacon_name += (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                                   (c >= '0' && c <= '9') || c == '_' || c == '-'
                               ? c
                               : '_';
        }
        EM_ASM(
            {
                try {
                    fetch('/heapchk/' + UTF8ToString($0) + '/0', {keepalive : true})
                        .catch(function() {});
                } catch (e) {
                }
            },
            beacon_name.c_str());
    }
#endif"""
SHADER_FAIL_MARKER = "SHADERFAIL-"

LINK_FAIL_ANCHOR = "    glGetProgramiv(program_id, GL_LINK_STATUS, &result);"
LINK_FAIL_INSERT = """    glGetProgramiv(program_id, GL_LINK_STATUS, &result);
#ifdef __EMSCRIPTEN__
    if (result == GL_FALSE) {
        std::string beacon_name = "LINKFAIL-";
        for (char c : debug_name) {
            beacon_name += (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                                   (c >= '0' && c <= '9') || c == '_' || c == '-'
                               ? c
                               : '_';
        }
        EM_ASM(
            {
                try {
                    fetch('/heapchk/' + UTF8ToString($0) + '/0', {keepalive : true})
                        .catch(function() {});
                } catch (e) {
                }
            },
            beacon_name.c_str());
    }
#endif"""
LINK_FAIL_MARKER = "LINKFAIL"

# 21. Round 5: shadow image guard, base-vertex draw fallback,
# guards for ES 3.1+/desktop-only entry points (see docstring).

SHADOW_IMAGE_ANCHOR = '    // Shadow Images\n    if (image_shadow_buffer != cur_state.image_shadow_buffer) {\n        glBindImageTexture(ImageUnits::ShadowBuffer, image_shadow_buffer, 0, GL_FALSE, 0,\n                           GL_READ_WRITE, GL_R32UI);\n    }\n\n    if (image_shadow_texture_px != cur_state.image_shadow_texture_px) {\n        glBindImageTexture(ImageUnits::ShadowTexturePX, image_shadow_texture_px, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_nx != cur_state.image_shadow_texture_nx) {\n        glBindImageTexture(ImageUnits::ShadowTextureNX, image_shadow_texture_nx, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_py != cur_state.image_shadow_texture_py) {\n        glBindImageTexture(ImageUnits::ShadowTexturePY, image_shadow_texture_py, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_ny != cur_state.image_shadow_texture_ny) {\n        glBindImageTexture(ImageUnits::ShadowTextureNY, image_shadow_texture_ny, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_pz != cur_state.image_shadow_texture_pz) {\n        glBindImageTexture(ImageUnits::ShadowTexturePZ, image_shadow_texture_pz, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_nz != cur_state.image_shadow_texture_nz) {\n        glBindImageTexture(ImageUnits::ShadowTextureNZ, image_shadow_texture_nz, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }'
SHADOW_IMAGE_INSERT = '// WebGL2 has no image units; shadow sampling is unavailable\n#ifndef __EMSCRIPTEN__\n    // Shadow Images\n    if (image_shadow_buffer != cur_state.image_shadow_buffer) {\n        glBindImageTexture(ImageUnits::ShadowBuffer, image_shadow_buffer, 0, GL_FALSE, 0,\n                           GL_READ_WRITE, GL_R32UI);\n    }\n\n    if (image_shadow_texture_px != cur_state.image_shadow_texture_px) {\n        glBindImageTexture(ImageUnits::ShadowTexturePX, image_shadow_texture_px, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_nx != cur_state.image_shadow_texture_nx) {\n        glBindImageTexture(ImageUnits::ShadowTextureNX, image_shadow_texture_nx, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_py != cur_state.image_shadow_texture_py) {\n        glBindImageTexture(ImageUnits::ShadowTexturePY, image_shadow_texture_py, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_ny != cur_state.image_shadow_texture_ny) {\n        glBindImageTexture(ImageUnits::ShadowTextureNY, image_shadow_texture_ny, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_pz != cur_state.image_shadow_texture_pz) {\n        glBindImageTexture(ImageUnits::ShadowTexturePZ, image_shadow_texture_pz, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n\n    if (image_shadow_texture_nz != cur_state.image_shadow_texture_nz) {\n        glBindImageTexture(ImageUnits::ShadowTextureNZ, image_shadow_texture_nz, 0, GL_FALSE, 0,\n                           GL_READ_ONLY, GL_R32UI);\n    }\n#endif'
SHADOW_IMAGE_MARKER = 'WebGL2 has no image units; shadow sampling is unavailable'

DRAW_BASE_VERTEX_ANCHOR = '        std::memcpy(buffer_ptr, index_data, index_buffer_size);\n        index_buffer.Unmap(index_buffer_size);\n\n        glDrawRangeElementsBaseVertex(primitive_mode, vertex_array_info.vs_input_index_min,\n                                      vertex_array_info.vs_input_index_max,\n                                      regs.pipeline.num_vertices,\n                                      index_u16 ? GL_UNSIGNED_SHORT : GL_UNSIGNED_BYTE,\n                                      reinterpret_cast<const void*>(buffer_offset),\n                                      -static_cast<GLint>(vertex_array_info.vs_input_index_min));\n    } else {'
DRAW_BASE_VERTEX_INSERT = '        std::tie(buffer_ptr, buffer_offset, std::ignore) = index_buffer.Map(index_buffer_size, 4);\n#ifdef __EMSCRIPTEN__\n        // WebGL2 has no base-vertex draw; rebase the indices to zero\n        // while copying (the vertex buffer starts at\n        // vs_input_index_min) and use a plain indexed draw.\n        if (index_u16) {\n            const u16* src = reinterpret_cast<const u16*>(index_data);\n            u16* dst = reinterpret_cast<u16*>(buffer_ptr);\n            for (u32 i = 0; i < regs.pipeline.num_vertices; ++i) {\n                dst[i] = static_cast<u16>(src[i] - vertex_array_info.vs_input_index_min);\n            }\n        } else {\n            const u8* src = index_data;\n            u8* dst = buffer_ptr;\n            for (u32 i = 0; i < regs.pipeline.num_vertices; ++i) {\n                dst[i] = static_cast<u8>(src[i] - vertex_array_info.vs_input_index_min);\n            }\n        }\n        index_buffer.Unmap(index_buffer_size);\n\n        glDrawElements(primitive_mode, regs.pipeline.num_vertices,\n                       index_u16 ? GL_UNSIGNED_SHORT : GL_UNSIGNED_BYTE,\n                       reinterpret_cast<const void*>(buffer_offset));\n#else\n        std::memcpy(buffer_ptr, index_data, index_buffer_size);\n        index_buffer.Unmap(index_buffer_size);\n\n        glDrawRangeElementsBaseVertex(primitive_mode, vertex_array_info.vs_input_index_min,\n                                      vertex_array_info.vs_input_index_max,\n                                      regs.pipeline.num_vertices,\n                                      index_u16 ? GL_UNSIGNED_SHORT : GL_UNSIGNED_BYTE,\n                                      reinterpret_cast<const void*>(buffer_offset),\n                                      -static_cast<GLint>(vertex_array_info.vs_input_index_min));\n#endif'
DRAW_BASE_VERTEX_MARKER = 'WebGL2 has no base-vertex draw'

BLIT_DS_MS_ANCHOR = '            glTexStorage2DMultisample(textarget, source.sample_count, GL_DEPTH24_STENCIL8,\n                                      temp_extent.width, temp_extent.height, true);'
BLIT_DS_MS_INSERT = '// no glTexStorage2DMultisample on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n            glTexStorage2DMultisample(textarget, source.sample_count, GL_DEPTH24_STENCIL8,\n                                      temp_extent.width, temp_extent.height, true);\n#endif'
BLIT_DS_MS_MARKER = 'no glTexStorage2DMultisample on Emscripten (WebGL2)'

BLIT_DS_COPY_ANCHOR = '        glCopyImageSubData(source.Handle(multisample ? 3 : 1), textarget, 0, copy.src_offset.x,\n                           copy.src_offset.y, 0, temp_tex.handle, textarget, 0, copy.src_offset.x,\n                           copy.src_offset.y, 0, copy.extent.width, copy.extent.height, 1);'
BLIT_DS_COPY_INSERT = '// no glCopyImageSubData in DS conversion on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glCopyImageSubData(source.Handle(multisample ? 3 : 1), textarget, 0, copy.src_offset.x,\n                           copy.src_offset.y, 0, temp_tex.handle, textarget, 0, copy.src_offset.x,\n                           copy.src_offset.y, 0, copy.extent.width, copy.extent.height, 1);\n#endif'
BLIT_DS_COPY_MARKER = 'no glCopyImageSubData in DS conversion on Emscripten (WebGL2)'

BLIT_REFINE_COPY_ANCHOR = '    glCopyImageSubData(surface.Handle(0), GL_TEXTURE_2D, 0, blit.src_rect.left,\n                       blit.src_rect.bottom, 0, SRC.tex.handle, GL_TEXTURE_2D, 0, 0, 0, 0,\n                       src_width, src_height, 1);'
BLIT_REFINE_COPY_INSERT = '// no glCopyImageSubData in refine blit on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n    glCopyImageSubData(surface.Handle(0), GL_TEXTURE_2D, 0, blit.src_rect.left,\n                       blit.src_rect.bottom, 0, SRC.tex.handle, GL_TEXTURE_2D, 0, 0, 0, 0,\n                       src_width, src_height, 1);\n#endif'
BLIT_REFINE_COPY_MARKER = 'no glCopyImageSubData in refine blit on Emscripten (WebGL2)'

TEX_MS_STORAGE_ANCHOR = '        glTexStorage2DMultisample(GL_TEXTURE_2D_MULTISAMPLE, samples, tuple.internal_format, width,\n                                  height, true);'
TEX_MS_STORAGE_INSERT = '// no glTexStorage2DMultisample in MakeHandle on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glTexStorage2DMultisample(GL_TEXTURE_2D_MULTISAMPLE, samples, tuple.internal_format, width,\n                                  height, true);\n#endif'
TEX_MS_STORAGE_MARKER = 'no glTexStorage2DMultisample in MakeHandle on Emscripten (WebGL2)'

TEX_CLEAR_ANCHOR = '    glClearTexSubImage(surface.Handle(), clear.texture_level, clear.texture_rect.left,\n                       clear.texture_rect.bottom, clear.texture_layer,\n                       clear.texture_rect.GetWidth(), clear.texture_rect.GetHeight(), 1, format,\n                       type, &clear.value);'
TEX_CLEAR_INSERT = '// no glClearTexSubImage on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n    glClearTexSubImage(surface.Handle(), clear.texture_level, clear.texture_rect.left,\n                       clear.texture_rect.bottom, clear.texture_layer,\n                       clear.texture_rect.GetWidth(), clear.texture_rect.GetHeight(), 1, format,\n                       type, &clear.value);\n#endif'
TEX_CLEAR_MARKER = 'no glClearTexSubImage on Emscripten (WebGL2)'

TEX_CLEAR_MS_ANCHOR = '        glClearTexSubImage(surface.Handle(3), clear.texture_level, clear.texture_rect.left,\n                           clear.texture_rect.bottom, clear.texture_layer,\n                           clear.texture_rect.GetWidth(), clear.texture_rect.GetHeight(), 1, format,\n                           type, &clear.value);'
TEX_CLEAR_MS_INSERT = '// no glClearTexSubImage for MSAA on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glClearTexSubImage(surface.Handle(3), clear.texture_level, clear.texture_rect.left,\n                           clear.texture_rect.bottom, clear.texture_layer,\n                           clear.texture_rect.GetWidth(), clear.texture_rect.GetHeight(), 1, format,\n                           type, &clear.value);\n#endif'
TEX_CLEAR_MS_MARKER = 'no glClearTexSubImage for MSAA on Emscripten (WebGL2)'

TEX_COPY_ANCHOR = '        glCopyImageSubData(source.Handle(), src_textarget, copy.src_level, copy.src_offset.x,\n                           copy.src_offset.y, copy.src_layer, dest.Handle(), dest_textarget,\n                           copy.dst_level, copy.dst_offset.x, copy.dst_offset.y, copy.dst_layer,\n                           copy.extent.width, copy.extent.height, 1);'
TEX_COPY_INSERT = '// no glCopyImageSubData in CopyTextures on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glCopyImageSubData(source.Handle(), src_textarget, copy.src_level, copy.src_offset.x,\n                           copy.src_offset.y, copy.src_layer, dest.Handle(), dest_textarget,\n                           copy.dst_level, copy.dst_offset.x, copy.dst_offset.y, copy.dst_layer,\n                           copy.extent.width, copy.extent.height, 1);\n#endif'
TEX_COPY_MARKER = 'no glCopyImageSubData in CopyTextures on Emscripten (WebGL2)'

TEX_COPY_HANDLE_ANCHOR = '        glCopyImageSubData(Handle(1), GL_TEXTURE_2D, level, 0, 0, 0, copy_texture.handle,\n                           GL_TEXTURE_2D, level, 0, 0, 0, width, height, 1);'
TEX_COPY_HANDLE_INSERT = '// no glCopyImageSubData in CopyHandle on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glCopyImageSubData(Handle(1), GL_TEXTURE_2D, level, 0, 0, 0, copy_texture.handle,\n                           GL_TEXTURE_2D, level, 0, 0, 0, width, height, 1);\n#endif'
TEX_COPY_HANDLE_MARKER = 'no glCopyImageSubData in CopyHandle on Emscripten (WebGL2)'

TEX_DOWNLOAD_SUB_ANCHOR = '        glGetTextureSubImage(Handle(0), download.texture_level, download.texture_rect.left,\n                             download.texture_rect.bottom, 0, download.texture_rect.GetWidth(),\n                             download.texture_rect.GetHeight(), 1, tuple.format, tuple.type,\n                             buf_size, staging.mapped.data());'
TEX_DOWNLOAD_SUB_INSERT = '// no glGetTextureSubImage on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glGetTextureSubImage(Handle(0), download.texture_level, download.texture_rect.left,\n                             download.texture_rect.bottom, 0, download.texture_rect.GetWidth(),\n                             download.texture_rect.GetHeight(), 1, tuple.format, tuple.type,\n                             buf_size, staging.mapped.data());\n#endif'
TEX_DOWNLOAD_SUB_MARKER = 'no glGetTextureSubImage on Emscripten (WebGL2)'

TEX_DOWNLOAD_FULL_ANCHOR = '        glGetTexImage(GL_TEXTURE_2D, download.texture_level, tuple.format, tuple.type,\n                      staging.mapped.data());'
TEX_DOWNLOAD_FULL_INSERT = '// no glGetTexImage on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glGetTexImage(GL_TEXTURE_2D, download.texture_level, tuple.format, tuple.type,\n                      staging.mapped.data());\n#endif'
TEX_DOWNLOAD_FULL_MARKER = 'no glGetTexImage on Emscripten (WebGL2)'

TEX_FB_PARAM_ANCHOR = '        glFramebufferParameteri(GL_DRAW_FRAMEBUFFER, GL_FRAMEBUFFER_DEFAULT_WIDTH,\n                                color->width * res_scale);\n        glFramebufferParameteri(GL_DRAW_FRAMEBUFFER, GL_FRAMEBUFFER_DEFAULT_HEIGHT,\n                                color->height * res_scale);'
TEX_FB_PARAM_INSERT = '// no glFramebufferParameteri on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glFramebufferParameteri(GL_DRAW_FRAMEBUFFER, GL_FRAMEBUFFER_DEFAULT_WIDTH,\n                                color->width * res_scale);\n        glFramebufferParameteri(GL_DRAW_FRAMEBUFFER, GL_FRAMEBUFFER_DEFAULT_HEIGHT,\n                                color->height * res_scale);\n#endif'
TEX_FB_PARAM_MARKER = 'no glFramebufferParameteri on Emscripten (WebGL2)'

RES_TEX_1D_ANCHOR = '        glTexStorage1D(target, levels, internalformat, width);'
RES_TEX_1D_INSERT = '// no glTexStorage1D on Emscripten (WebGL2)\n#ifndef __EMSCRIPTEN__\n        glTexStorage1D(target, levels, internalformat, width);\n#endif'
RES_TEX_1D_MARKER = 'no glTexStorage1D on Emscripten (WebGL2)'

# 22. Stream-buffer CPU staging on Emscripten (see docstring).

STREAM_INCLUDE_ANCHOR = '#include <tuple>'
STREAM_INCLUDE_INSERT = '#include <memory>\n#include <tuple>'
STREAM_INCLUDE_MARKER = '#include <memory>'

STREAM_MEMBER_ANCHOR = '    u8* mapped_ptr = nullptr;'
STREAM_MEMBER_INSERT = '    u8* mapped_ptr = nullptr;\n#ifdef __EMSCRIPTEN__\n    // CPU staging for Map/Unmap; WebGL2 has no buffer mapping.\n    // Uninitialized allocation: pages are touched only where\n    // chunks are written, unlike a value-initialized vector.\n    std::unique_ptr<u8[]> staging;\n#endif'
STREAM_MEMBER_MARKER = 'CPU staging for Map/Unmap'

STREAM_CTOR_STORAGE_ANCHOR = '    if (GLAD_GL_ARB_buffer_storage) {'
STREAM_CTOR_STORAGE_INSERT = '    // Buffer storage does not exist in WebGL2.\n#ifdef __EMSCRIPTEN__\n    if (false) {\n#else\n    if (GLAD_GL_ARB_buffer_storage) {\n#endif'
STREAM_CTOR_STORAGE_MARKER = 'Buffer storage does not exist in WebGL2'

STREAM_CTOR_STAGING_ANCHOR = '    } else {\n        glBufferData(gl_target, allocate_size, nullptr, GL_STREAM_DRAW);\n    }'
STREAM_CTOR_STAGING_INSERT = '    } else {\n        glBufferData(gl_target, allocate_size, nullptr, GL_STREAM_DRAW);\n    }\n#ifdef __EMSCRIPTEN__\n    if (buffer_size > 0) {\n        staging.reset(new u8[buffer_size]);\n    }\n#endif'
STREAM_CTOR_STAGING_MARKER = 'staging.reset(new u8[buffer_size])'

STREAM_MAP_ANCHOR = '    if (invalidate || !persistent) {\n        MICROPROFILE_SCOPE(OpenGL_StreamBuffer);\n        GLbitfield flags = GL_MAP_WRITE_BIT | (persistent ? GL_MAP_PERSISTENT_BIT : 0) |\n                           (coherent ? GL_MAP_COHERENT_BIT : GL_MAP_FLUSH_EXPLICIT_BIT) |\n                           (invalidate ? GL_MAP_INVALIDATE_BUFFER_BIT : GL_MAP_UNSYNCHRONIZED_BIT);\n        mapped_ptr = static_cast<u8*>(\n            glMapBufferRange(gl_target, buffer_pos, buffer_size - buffer_pos, flags));\n        mapped_offset = buffer_pos;\n    }\n\n    return std::make_tuple(mapped_ptr + buffer_pos - mapped_offset, buffer_pos, invalidate);'
STREAM_MAP_INSERT = "#ifdef __EMSCRIPTEN__\n    // WebGL2 has no buffer mapping (and Emscripten's emulation\n    // rejects MAP_UNSYNCHRONIZED, returning null); write into CPU\n    // staging and upload on Unmap.\n    mapped_ptr = staging.get();\n    mapped_offset = 0;\n    return std::make_tuple(mapped_ptr + buffer_pos, buffer_pos, invalidate);\n#else\n    if (invalidate || !persistent) {\n        MICROPROFILE_SCOPE(OpenGL_StreamBuffer);\n        GLbitfield flags = GL_MAP_WRITE_BIT | (persistent ? GL_MAP_PERSISTENT_BIT : 0) |\n                           (coherent ? GL_MAP_COHERENT_BIT : GL_MAP_FLUSH_EXPLICIT_BIT) |\n                           (invalidate ? GL_MAP_INVALIDATE_BUFFER_BIT : GL_MAP_UNSYNCHRONIZED_BIT);\n        mapped_ptr = static_cast<u8*>(\n            glMapBufferRange(gl_target, buffer_pos, buffer_size - buffer_pos, flags));\n        mapped_offset = buffer_pos;\n    }\n\n    return std::make_tuple(mapped_ptr + buffer_pos - mapped_offset, buffer_pos, invalidate);\n#endif"
STREAM_MAP_MARKER = 'WebGL2 has no buffer mapping (and Emscripten'

STREAM_UNMAP_ANCHOR = 'void OGLStreamBuffer::Unmap(GLsizeiptr size) {\n    ASSERT(size <= mapped_size);\n\n    if (!coherent && size > 0) {\n        glFlushMappedBufferRange(gl_target, buffer_pos - mapped_offset, size);\n    }\n\n    if (!persistent) {\n        glUnmapBuffer(gl_target);\n    }\n\n    buffer_pos += size;\n}'
STREAM_UNMAP_INSERT = 'void OGLStreamBuffer::Unmap(GLsizeiptr size) {\n    ASSERT(size <= mapped_size);\n\n#ifdef __EMSCRIPTEN__\n    if (size > 0) {\n        // Upload the staged chunk, restoring the previous binding\n        // so the OpenGLState tracker stays in sync.\n        GLenum binding_query = 0;\n        switch (gl_target) {\n        case GL_ARRAY_BUFFER:\n            binding_query = GL_ARRAY_BUFFER_BINDING;\n            break;\n        case GL_ELEMENT_ARRAY_BUFFER:\n            binding_query = GL_ELEMENT_ARRAY_BUFFER_BINDING;\n            break;\n        case GL_UNIFORM_BUFFER:\n            binding_query = GL_UNIFORM_BUFFER_BINDING;\n            break;\n        default:\n            break;\n        }\n        GLint prev_binding = 0;\n        if (binding_query != 0) {\n            glGetIntegerv(binding_query, &prev_binding);\n        }\n        glBindBuffer(gl_target, gl_buffer.handle);\n        glBufferSubData(gl_target, buffer_pos, size, staging.get() + buffer_pos);\n        if (binding_query != 0) {\n            glBindBuffer(gl_target, static_cast<GLuint>(prev_binding));\n        }\n    }\n#else\n    if (!coherent && size > 0) {\n        glFlushMappedBufferRange(gl_target, buffer_pos - mapped_offset, size);\n    }\n\n    if (!persistent) {\n        glUnmapBuffer(gl_target);\n    }\n#endif\n\n    buffer_pos += size;\n}'
STREAM_UNMAP_MARKER = 'Upload the staged chunk'

# 23. TextureBufferSize fix + exception beacon (see docstring).

TEXBUFSIZE_ANCHOR = '[[nodiscard]] GLsizeiptr TextureBufferSize(const Driver& driver, bool is_lf) {\n    // Use the smallest texel size from the texel views\n    // which corresponds to GL_RG32F\n    GLint max_texel_buffer_size;'
TEXBUFSIZE_INSERT = "[[nodiscard]] GLsizeiptr TextureBufferSize(const Driver& driver, bool is_lf) {\n#ifdef __EMSCRIPTEN__\n    // GL_MAX_TEXTURE_BUFFER_SIZE does not exist in WebGL2; the\n    // query would leave the value uninitialized. The LUT upload\n    // path does not use these buffers' storage anyway.\n    (void)driver;\n    (void)is_lf;\n    return 4096; // storage unused; see above\n#else\n    // Use the smallest texel size from the texel views\n    // which corresponds to GL_RG32F\n    GLint max_texel_buffer_size;"
TEXBUFSIZE_MARKER = 'GL_MAX_TEXTURE_BUFFER_SIZE does not exist in WebGL2'

TEXBUFSIZE_END_ANCHOR = '    return candidate;\n}'
TEXBUFSIZE_END_INSERT = '    return candidate;\n#endif\n}'
TEXBUFSIZE_END_MARKER = 'return candidate;\n#endif'

EXC_HELPER_ANCHOR = 'void retro_init() {'
EXC_HELPER_INSERT = '#ifdef __EMSCRIPTEN__\n#include <exception>\n// Diagnostic: an uncaught C++ exception reaches JS as a bare\n// pointer number; beacon its what() before dying.\nstatic void BeaconTerminate() {\n    std::string label = "EXC-unknown";\n    try {\n        if (std::current_exception()) {\n            std::rethrow_exception(std::current_exception());\n        }\n    } catch (const std::exception& e) {\n        label = "EXC-";\n        for (const char* p = e.what(); *p && label.size() < 72; ++p) {\n            const char c = *p;\n            label += (std::isalnum(static_cast<unsigned char>(c)) || c == \'-\' || c == \'_\')\n                         ? c\n                         : \'-\';\n        }\n    } catch (...) {\n    }\n    EM_ASM(\n        {\n            var label = UTF8ToString($0);\n            fetch(\'/heapchk/\' + label + \'/0\', {keepalive : true}).catch(function() {});\n        },\n        label.c_str());\n    std::abort();\n}\n#endif\n\nvoid retro_init() {'
EXC_HELPER_MARKER = 'BeaconTerminate'

EXC_INSTALL_ANCHOR = 'void retro_init() {\n    emu_instance = new CitraLibRetro();'
EXC_INSTALL_INSERT = 'void retro_init() {\n#ifdef __EMSCRIPTEN__\n    std::set_terminate(BeaconTerminate);\n#endif\n    emu_instance = new CitraLibRetro();'
EXC_INSTALL_MARKER = 'std::set_terminate(BeaconTerminate)'

# 24. Stream buffer size trims on Emscripten (see docstring).

BUFSIZES_ANCHOR = 'constexpr std::size_t VERTEX_BUFFER_SIZE = 16_MiB;\nconstexpr std::size_t INDEX_BUFFER_SIZE = 2_MiB;\nconstexpr std::size_t UNIFORM_BUFFER_SIZE = 8_MiB;'
BUFSIZES_INSERT = '#ifdef __EMSCRIPTEN__\n// Halved for the iOS jetsam budget; chunk sizes stay well below.\nconstexpr std::size_t VERTEX_BUFFER_SIZE = 8_MiB;\nconstexpr std::size_t INDEX_BUFFER_SIZE = 1_MiB;\nconstexpr std::size_t UNIFORM_BUFFER_SIZE = 4_MiB;\n#else\nconstexpr std::size_t VERTEX_BUFFER_SIZE = 16_MiB;\nconstexpr std::size_t INDEX_BUFFER_SIZE = 2_MiB;\nconstexpr std::size_t UNIFORM_BUFFER_SIZE = 8_MiB;\n#endif'
BUFSIZES_MARKER = 'Halved for the iOS jetsam budget'






def patch_file(path: Path, anchor: str, insert: str, marker: str, label: str) -> bool:
    src = path.read_text()
    if marker in src:
        print(f"{label}: already applied, skipping")
        return True
    if anchor not in src:
        print(f"error: anchor not found in {path} ({label})", file=sys.stderr)
        return False
    path.write_text(src.replace(anchor, insert, 1))
    print(f"{label}: patched {path}")
    return True


def main() -> int:
    root = Path(sys.argv[1])
    robin_map = root / "externals" / "dynarmic" / "externals" / "robin-map" / "CMakeLists.txt"
    if not robin_map.exists():
        print(f"error: bundled robin-map not found at {robin_map}", file=sys.stderr)
        return 1
    ok = patch_file(root / "CMakeLists.txt", ROBIN_ANCHOR, ROBIN_INSERT, ROBIN_MARKER,
                    "robin-map fallback")
    ok = patch_file(root / "externals" / "libressl" / "crypto" / "compat" / "arc4random.h",
                    ARC4_ANCHOR, ARC4_INSERT, ARC4_MARKER, "libressl arc4random") and ok
    ok = patch_file(root / "src" / "core" / "CMakeLists.txt",
                    TICKS_ANCHOR, TICKS_INSERT, TICKS_MARKER, "arm_tick_counts for FastInterp") and ok
    ok = patch_file(root / "src" / "common" / "thread.cpp",
                    THREAD_ANCHOR, THREAD_INSERT, THREAD_MARKER, "thread name on Emscripten") and ok
    ok = patch_file(root / "src" / "citra_libretro" / "CMakeLists.txt",
                    GLES_ANCHOR, GLES_INSERT, GLES_MARKER, "USING_GLES on Emscripten") and ok
    libretro_cpp = root / "src" / "citra_libretro" / "citra_libretro.cpp"
    ok = patch_file(libretro_cpp, DEFER_FIELD_ANCHOR, DEFER_FIELD_INSERT,
                    DEFER_FIELD_MARKER, "load_deferred field") and ok
    ok = patch_file(libretro_cpp, DEFER_CTX_ANCHOR, DEFER_CTX_INSERT,
                    DEFER_CTX_MARKER, "defer load in context_reset") and ok
    ok = patch_file(libretro_cpp, DEFER_RUN_ANCHOR, DEFER_RUN_INSERT,
                    DEFER_RUN_MARKER, "deferred load in retro_run") and ok
    ok = patch_file(libretro_cpp, DEFER_FWD_ANCHOR, DEFER_FWD_INSERT,
                    DEFER_FWD_MARKER, "do_load_game forward declaration") and ok
    memory_cpp = root / "src" / "core" / "memory.cpp"
    ok = patch_file(memory_cpp, FCRAM_HELPER_ANCHOR, FCRAM_HELPER_INSERT,
                    FCRAM_HELPER_MARKER, "FCRAM size helper") and ok
    ok = patch_file(memory_cpp, FCRAM_ALLOC_ANCHOR, FCRAM_ALLOC_INSERT,
                    FCRAM_ALLOC_MARKER, "FCRAM allocation size") and ok
    memory_h = root / "src" / "core" / "memory.h"
    ok = patch_file(memory_h, PT_INCLUDE_ANCHOR, PT_INCLUDE_INSERT,
                    PT_INCLUDE_MARKER, "page table sparse includes") and ok
    ok = patch_file(memory_h, PT_REFS_ANCHOR, PT_REFS_INSERT,
                    PT_REFS_MARKER, "page table sparse refs") and ok
    ok = patch_file(memory_h, PT_ENTRY_ANCHOR, PT_ENTRY_INSERT,
                    PT_ENTRY_MARKER, "page table sparse entry assignment") and ok
    ok = patch_file(memory_h, PT_REF_ANCHOR, PT_REF_INSERT,
                    PT_REF_MARKER, "page table sparse Ref()") and ok
    ok = patch_file(memory_h, PT_SERIALIZE_ANCHOR, PT_SERIALIZE_INSERT,
                    PT_SERIALIZE_MARKER, "page table sparse serialize") and ok
    ok = patch_file(memory_cpp, PT_CLEAR_ANCHOR, PT_CLEAR_INSERT,
                    PT_CLEAR_MARKER, "page table sparse Clear()") and ok
    ok = patch_file(libretro_cpp, SS_SIZE_ANCHOR, SS_SIZE_INSERT,
                    SS_SIZE_MARKER, "serialize_size unsupported on Emscripten") and ok
    core_cpp = root / "src" / "core" / "core.cpp"
    ok = patch_file(core_cpp, HEAPCHK_CORE_HELPER_ANCHOR, HEAPCHK_CORE_HELPER_INSERT,
                    HEAPCHK_CORE_HELPER_MARKER, "heap checkpoint helper (core)") and ok
    ok = patch_file(core_cpp, HEAPCHK_C2A_ANCHOR, HEAPCHK_C2A_INSERT,
                    HEAPCHK_C2A_MARKER, "heap checkpoint C2a after memory") and ok
    ok = patch_file(core_cpp, HEAPCHK_C2B_ANCHOR, HEAPCHK_C2B_INSERT,
                    HEAPCHK_C2B_MARKER, "heap checkpoint C2b after cpu cores") and ok
    ok = patch_file(core_cpp, HEAPCHK_C2C_ANCHOR, HEAPCHK_C2C_INSERT,
                    HEAPCHK_C2C_MARKER, "heap checkpoint C2c after services") and ok
    ok = patch_file(core_cpp, HEAPCHK_C2D_ANCHOR, HEAPCHK_C2D_INSERT,
                    HEAPCHK_C2D_MARKER, "heap checkpoint C2d after gpu") and ok
    ok = patch_file(core_cpp, HEAPCHK_C2_ANCHOR, HEAPCHK_C2_INSERT,
                    HEAPCHK_C2_MARKER, "heap checkpoint C2 after init") and ok
    ok = patch_file(core_cpp, HEAPCHK_C3_ANCHOR, HEAPCHK_C3_INSERT,
                    HEAPCHK_C3_MARKER, "heap checkpoint C3 after apploader load") and ok
    ok = patch_file(libretro_cpp, HEAPCHK_LR_HELPER_ANCHOR, HEAPCHK_LR_HELPER_INSERT,
                    HEAPCHK_LR_HELPER_MARKER, "heap checkpoint helper (libretro)") and ok
    ok = patch_file(libretro_cpp, HEAPCHK_C0_ANCHOR, HEAPCHK_C0_INSERT,
                    HEAPCHK_C0_MARKER, "heap checkpoint C0 load game entry") and ok
    ok = patch_file(libretro_cpp, HEAPCHK_C1_ANCHOR, HEAPCHK_C1_INSERT,
                    HEAPCHK_C1_MARKER, "heap checkpoint C1 do_load_game entry") and ok
    ok = patch_file(libretro_cpp, HEAPCHK_C4_ANCHOR, HEAPCHK_C4_INSERT,
                    HEAPCHK_C4_MARKER, "heap checkpoint C4 do_load_game exit") and ok
    ok = patch_file(libretro_cpp, HEAPCHK_C5_ANCHOR, HEAPCHK_C5_INSERT,
                    HEAPCHK_C5_MARKER, "heap checkpoints C5/C6/C7 frames") and ok
    pica_core_cpp = root / "src" / "video_core" / "pica" / "pica_core.cpp"
    ok = patch_file(pica_core_cpp, HEAPCHK_PICA_HELPER_ANCHOR, HEAPCHK_PICA_HELPER_INSERT,
                    HEAPCHK_PICA_HELPER_MARKER, "heap beacon helper + C2d0 (pica)") and ok
    ok = patch_file(pica_core_cpp, HEAPCHK_PICA_EXIT_ANCHOR, HEAPCHK_PICA_EXIT_INSERT,
                    HEAPCHK_PICA_EXIT_MARKER, "heap beacon C2d1 after pica") and ok
    sw_renderer_cpp = root / "src" / "video_core" / "renderer_software" / "renderer_software.cpp"
    ok = patch_file(sw_renderer_cpp, HEAPCHK_SW_HELPER_ANCHOR, HEAPCHK_SW_HELPER_INSERT,
                    HEAPCHK_SW_HELPER_MARKER, "heap beacon helper (software renderer)") and ok
    ok = patch_file(sw_renderer_cpp, HEAPCHK_SW_CTOR_ANCHOR, HEAPCHK_SW_CTOR_INSERT,
                    HEAPCHK_SW_CTOR_MARKER, "heap beacon C2d2 after software renderer") and ok
    ok = patch_file(libretro_cpp, PTHREAD_STACK_ANCHOR, PTHREAD_STACK_INSERT,
                    PTHREAD_STACK_MARKER, "shrink default pthread stack (heap fix)") and ok
    gl_shader_util_cpp = root / "src" / "video_core" / "renderer_opengl" / "gl_shader_util.cpp"
    ok = patch_file(gl_shader_util_cpp, GLSL_ADAPT_ANCHOR, GLSL_ADAPT_INSERT,
                    GLSL_ADAPT_MARKER, "GLSL ES 3.00 source rewrite") and ok
    ok = patch_file(gl_shader_util_cpp, GLSL_PREAMBLE_ANCHOR, GLSL_PREAMBLE_INSERT,
                    GLSL_PREAMBLE_MARKER, "GLSL 300 es preamble") and ok
    ok = patch_file(gl_shader_util_cpp, GLSL_LINK_ANCHOR, GLSL_LINK_INSERT,
                    GLSL_LINK_MARKER, "API-side bindings after link") and ok
    ok = patch_file(root / "src" / "citra_libretro" / "input" / "mouse_tracker.cpp",
                    MOUSE_ANCHOR, MOUSE_INSERT, MOUSE_MARKER,
                    "mouse tracker attribute guard") and ok
    ok = patch_file(root / "src" / "video_core" / "renderer_opengl" / "gl_shader_manager.cpp",
                    GS_ANCHOR, GS_INSERT, GS_MARKER, "no geometry shaders on Emscripten") and ok
    gl_rasterizer_cpp = root / "src" / "video_core" / "renderer_opengl" / "gl_rasterizer.cpp"
    ok = patch_file(gl_rasterizer_cpp, LUT_CTOR_ANCHOR, LUT_CTOR_INSERT,
                    LUT_CTOR_MARKER, "LUT 2D textures in constructor") and ok
    ok = patch_file(gl_rasterizer_cpp, LUT_HELPER_ANCHOR, LUT_HELPER_INSERT,
                    LUT_HELPER_MARKER, "LUT texture upload helper") and ok
    ok = patch_file(gl_rasterizer_cpp, LUT_LF_HEAD_ANCHOR, LUT_LF_HEAD_INSERT,
                    LUT_LF_HEAD_MARKER, "LF LUT staging (head)") and ok
    ok = patch_file(gl_rasterizer_cpp, LUT_LF_TAIL_ANCHOR, LUT_LF_TAIL_INSERT,
                    LUT_LF_TAIL_MARKER, "LF LUT staging (tail)") and ok
    ok = patch_file(gl_rasterizer_cpp, LUT_MAIN_HEAD_ANCHOR, LUT_MAIN_HEAD_INSERT,
                    LUT_MAIN_HEAD_MARKER, "proctex LUT staging (head)") and ok
    ok = patch_file(gl_rasterizer_cpp, LUT_MAIN_TAIL_ANCHOR, LUT_MAIN_TAIL_INSERT,
                    LUT_MAIN_TAIL_MARKER, "proctex LUT staging (tail)") and ok
    gl_state_cpp = root / "src" / "video_core" / "renderer_opengl" / "gl_state.cpp"
    ok = patch_file(gl_state_cpp, LUT_STATE_LF_ANCHOR, LUT_STATE_LF_INSERT,
                    LUT_STATE_LF_MARKER, "bind LF LUT as 2D texture") and ok
    ok = patch_file(gl_state_cpp, LUT_STATE_RG_ANCHOR, LUT_STATE_RG_INSERT,
                    LUT_STATE_RG_MARKER, "bind RG LUT as 2D texture") and ok
    ok = patch_file(gl_state_cpp, LUT_STATE_RGBA_ANCHOR, LUT_STATE_RGBA_INSERT,
                    LUT_STATE_RGBA_MARKER, "bind RGBA LUT as 2D texture") and ok
    ok = patch_file(gl_rasterizer_cpp, SAMPLE_SHADING_ANCHOR, SAMPLE_SHADING_INSERT,
                    SAMPLE_SHADING_MARKER, "no sample shading on Emscripten") and ok
    gl_blit_helper_cpp = root / "src" / "video_core" / "renderer_opengl" / "gl_blit_helper.cpp"
    ok = patch_file(gl_blit_helper_cpp, BLIT_HELPERS_ANCHOR, BLIT_HELPERS_INSERT,
                    BLIT_HELPERS_MARKER, "blit uniform helpers") and ok
    ok = patch_file(gl_blit_helper_cpp, BLIT_CREATE_ANCHOR, BLIT_CREATE_INSERT,
                    BLIT_CREATE_MARKER, "blit CreateProgram uniforms") and ok
    ok = patch_file(gl_blit_helper_cpp, BLIT_XBRZ_ANCHOR, BLIT_XBRZ_INSERT,
                    BLIT_XBRZ_MARKER, "blit xbrz uniform") and ok
    ok = patch_file(gl_blit_helper_cpp, BLIT_SETPARAMS_ANCHOR, BLIT_SETPARAMS_INSERT,
                    BLIT_SETPARAMS_MARKER, "blit SetParams uniforms") and ok
    ok = patch_file(root / "src" / "video_core" / "renderer_opengl" / "gl_texture_runtime.cpp",
                    OBJECT_LABEL_ANCHOR, OBJECT_LABEL_INSERT, OBJECT_LABEL_MARKER,
                    "no glObjectLabel on Emscripten") and ok
    ok = patch_file(gl_shader_util_cpp, SHADER_BEACON_INCLUDE_ANCHOR,
                    SHADER_BEACON_INCLUDE_INSERT, SHADER_BEACON_INCLUDE_MARKER,
                    "emscripten.h include for shader beacons") and ok
    ok = patch_file(gl_shader_util_cpp, SHADER_FAIL_ANCHOR, SHADER_FAIL_INSERT,
                    SHADER_FAIL_MARKER, "shader compile failure beacon") and ok
    ok = patch_file(gl_shader_util_cpp, LINK_FAIL_ANCHOR, LINK_FAIL_INSERT,
                    LINK_FAIL_MARKER, "program link failure beacon") and ok
    ok = patch_file(gl_state_cpp, SHADOW_IMAGE_ANCHOR, SHADOW_IMAGE_INSERT,
                    SHADOW_IMAGE_MARKER, "no glBindImageTexture on Emscripten") and ok
    ok = patch_file(gl_rasterizer_cpp, DRAW_BASE_VERTEX_ANCHOR, DRAW_BASE_VERTEX_INSERT,
                    DRAW_BASE_VERTEX_MARKER, "indexed draw without base vertex") and ok
    for anchor, insert, marker, label in [
        (BLIT_DS_MS_ANCHOR, BLIT_DS_MS_INSERT, BLIT_DS_MS_MARKER,
         "no multisample storage in DS conversion"),
        (BLIT_DS_COPY_ANCHOR, BLIT_DS_COPY_INSERT, BLIT_DS_COPY_MARKER,
         "no image copy in DS conversion"),
        (BLIT_REFINE_COPY_ANCHOR, BLIT_REFINE_COPY_INSERT, BLIT_REFINE_COPY_MARKER,
         "no image copy in refine blit"),
    ]:
        ok = patch_file(gl_blit_helper_cpp, anchor, insert, marker, label) and ok
    gl_texture_runtime_cpp = (root / "src" / "video_core" / "renderer_opengl" /
                              "gl_texture_runtime.cpp")
    for anchor, insert, marker, label in [
        (TEX_MS_STORAGE_ANCHOR, TEX_MS_STORAGE_INSERT, TEX_MS_STORAGE_MARKER,
         "no multisample storage in MakeHandle"),
        (TEX_CLEAR_ANCHOR, TEX_CLEAR_INSERT, TEX_CLEAR_MARKER,
         "no glClearTexSubImage"),
        (TEX_CLEAR_MS_ANCHOR, TEX_CLEAR_MS_INSERT, TEX_CLEAR_MS_MARKER,
         "no glClearTexSubImage for MSAA"),
        (TEX_COPY_ANCHOR, TEX_COPY_INSERT, TEX_COPY_MARKER,
         "no image copy in CopyTextures"),
        (TEX_COPY_HANDLE_ANCHOR, TEX_COPY_HANDLE_INSERT, TEX_COPY_HANDLE_MARKER,
         "no image copy in CopyHandle"),
        (TEX_DOWNLOAD_SUB_ANCHOR, TEX_DOWNLOAD_SUB_INSERT, TEX_DOWNLOAD_SUB_MARKER,
         "no glGetTextureSubImage"),
        (TEX_DOWNLOAD_FULL_ANCHOR, TEX_DOWNLOAD_FULL_INSERT, TEX_DOWNLOAD_FULL_MARKER,
         "no glGetTexImage"),
        (TEX_FB_PARAM_ANCHOR, TEX_FB_PARAM_INSERT, TEX_FB_PARAM_MARKER,
         "no glFramebufferParameteri"),
    ]:
        ok = patch_file(gl_texture_runtime_cpp, anchor, insert, marker, label) and ok
    ok = patch_file(root / "src" / "video_core" / "renderer_opengl" / "gl_resource_manager.cpp",
                    RES_TEX_1D_ANCHOR, RES_TEX_1D_INSERT, RES_TEX_1D_MARKER,
                    "no glTexStorage1D") and ok
    gl_stream_buffer_h = (root / "src" / "video_core" / "renderer_opengl" /
                          "gl_stream_buffer.h")
    gl_stream_buffer_cpp = (root / "src" / "video_core" / "renderer_opengl" /
                            "gl_stream_buffer.cpp")
    for path, anchor, insert, marker, label in [
        (gl_stream_buffer_h, STREAM_INCLUDE_ANCHOR, STREAM_INCLUDE_INSERT,
         STREAM_INCLUDE_MARKER, "stream buffer vector include"),
        (gl_stream_buffer_h, STREAM_MEMBER_ANCHOR, STREAM_MEMBER_INSERT,
         STREAM_MEMBER_MARKER, "stream buffer staging member"),
        (gl_stream_buffer_cpp, STREAM_CTOR_STORAGE_ANCHOR, STREAM_CTOR_STORAGE_INSERT,
         STREAM_CTOR_STORAGE_MARKER, "no buffer storage on Emscripten"),
        (gl_stream_buffer_cpp, STREAM_CTOR_STAGING_ANCHOR, STREAM_CTOR_STAGING_INSERT,
         STREAM_CTOR_STAGING_MARKER, "stream buffer staging resize"),
        (gl_stream_buffer_cpp, STREAM_MAP_ANCHOR, STREAM_MAP_INSERT,
         STREAM_MAP_MARKER, "stream buffer Map staging"),
        (gl_stream_buffer_cpp, STREAM_UNMAP_ANCHOR, STREAM_UNMAP_INSERT,
         STREAM_UNMAP_MARKER, "stream buffer Unmap upload"),
    ]:
        ok = patch_file(path, anchor, insert, marker, label) and ok
    citra_libretro_cpp = root / "src" / "citra_libretro" / "citra_libretro.cpp"
    for path, anchor, insert, marker, label in [
        (gl_rasterizer_cpp, TEXBUFSIZE_ANCHOR, TEXBUFSIZE_INSERT,
         TEXBUFSIZE_MARKER, "TextureBufferSize fixed size on Emscripten"),
        (gl_rasterizer_cpp, TEXBUFSIZE_END_ANCHOR, TEXBUFSIZE_END_INSERT,
         TEXBUFSIZE_END_MARKER, "TextureBufferSize end guard"),
        (citra_libretro_cpp, EXC_HELPER_ANCHOR, EXC_HELPER_INSERT,
         EXC_HELPER_MARKER, "exception terminate beacon helper"),
        (citra_libretro_cpp, EXC_INSTALL_ANCHOR, EXC_INSTALL_INSERT,
         EXC_INSTALL_MARKER, "exception terminate beacon install"),
        (gl_rasterizer_cpp, BUFSIZES_ANCHOR, BUFSIZES_INSERT,
         BUFSIZES_MARKER, "stream buffer sizes halved on Emscripten"),
    ]:
        ok = patch_file(path, anchor, insert, marker, label) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
