#!/usr/bin/env python3
"""Apply the unified diffs in patches/ to a cloned Azahar tree.

Usage: python3 patch-azahar.py <path-to-azahar-source>

Each patches/*.patch file is applied with `git apply` in name
order. A patch that reverse-applies cleanly is already applied
and is skipped, so re-running is safe. The patch contents and
their history live in patches/README.md.
"""

import subprocess
import sys
from pathlib import Path


def git_apply(tree: Path, patch: Path, *extra: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(tree), "apply", *extra, str(patch)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 and "--check" not in extra:
        print(result.stderr, file=sys.stderr)
    return result.returncode == 0


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    tree = Path(sys.argv[1]).resolve()
    patches = sorted((Path(__file__).resolve().parent / "patches").glob("*.patch"))
    if not patches:
        print("no patches found", file=sys.stderr)
        return 1
    ok = True
    for patch in patches:
        if git_apply(tree, patch, "--reverse", "--check"):
            print(f"{patch.name}: already applied")
        elif git_apply(tree, patch):
            print(f"{patch.name}: applied")
        else:
            print(f"{patch.name}: FAILED", file=sys.stderr)
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
