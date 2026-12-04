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
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
