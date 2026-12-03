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

The patch is idempotent: running it twice is a no-op.
"""

import sys
from pathlib import Path

ANCHOR = "find_package(tsl-robin-map QUIET)\n"
INSERT = ANCHOR + """
# Fallback for generic (non-x86_64/arm64) builds: dynarmic is not added on
# these targets, so its bundled robin-map never defines tsl::robin_map even
# though video_core and citra_libretro link against it.
if (NOT TARGET tsl::robin_map)
    add_subdirectory(externals/dynarmic/externals/robin-map)
endif()
"""
MARKER = "Fallback for generic (non-x86_64/arm64) builds"


def main() -> int:
    root = Path(sys.argv[1])
    cmake_lists = root / "CMakeLists.txt"
    robin_map = root / "externals" / "dynarmic" / "externals" / "robin-map" / "CMakeLists.txt"
    if not robin_map.exists():
        print(f"error: bundled robin-map not found at {robin_map}", file=sys.stderr)
        return 1
    src = cmake_lists.read_text()
    if MARKER in src:
        print("patch already applied, skipping")
        return 0
    if ANCHOR not in src:
        print("error: anchor line not found in CMakeLists.txt", file=sys.stderr)
        return 1
    cmake_lists.write_text(src.replace(ANCHOR, INSERT, 1))
    print("patched CMakeLists.txt: added tsl::robin_map fallback")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
