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
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
