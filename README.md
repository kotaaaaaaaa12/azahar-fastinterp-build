# Azahar FastInterp core for EmulatorJS (self-build)

Builds the **upstream Azahar 2127.1** libretro core as an EmulatorJS
`azahar-thread-wasm.data` package using GitHub Actions and
[EmulatorJS/build](https://github.com/EmulatorJS/build)'s `build.sh`.

## Why

RetroVault's pinned EmulatorJS core (Azahar 2.0.3) runs 3DS games at ~15 FPS
in Safari:

- The WASM build contains no Dynarmic JIT — and it never can: Dynarmic only
  targets x86-64/AArch64 hosts, and the WebAssembly sandbox cannot execute
  dynamically generated native code. The core itself logs
  `CPU JIT requested, but Dynarmic not available` and falls back to the
  legacy **DynCom** interpreter.
- Azahar **2127.0** (2026-11-23) added **FastInterp**, a rewritten fast
  interpreter for JIT-less environments (upstream reports full-speed
  emulation on iOS devices as old as the iPhone XS). EmulatorJS's own builds
  (including nightly, checked 2026-12-04) still ship the pre-FastInterp core.

## How the build works

`.github/workflows/build.yml`:

1. Installs the EmulatorJS build dependencies and Emscripten **3.1.74**
   (the version pinned by EmulatorJS/build's `build_env.sh`).
2. Clones `EmulatorJS/build` and replaces its `cores.json` with this repo's
   single-core version, which points the `azahar` stanza at
   `azahar-emu/azahar` instead of the EmulatorJS fork, with two extra CMake
   flags (`CITRA_WARNINGS_AS_ERRORS=OFF`, `ENABLE_LTO=OFF`,
   `ENABLE_GDBSTUB=OFF`).
3. Pre-clones Azahar at tag **2127.1** (recursive, with submodules) into
   `ejs-build/compile/azahar`, because `build.sh`'s own `--depth 1` clone
   cannot check out a tag. `cores.json` has no `branch` field on purpose.
4. Runs `bash build.sh --core=azahar`, then verifies the produced wasm
   actually contains FastInterp symbols/strings and uploads:
   - artifact `azahar-fastinterp-core`: `azahar.zip` +
     `azahar-thread-wasm.data`
   - artifact `build-logs`: compile/emake logs (always uploaded)

The workflow runs on every push to `main`, or manually via
*Actions → Build Azahar FastInterp core for EmulatorJS → Run workflow*
(the Azahar ref can be changed there; default `2127.1`).

## Using the built core in RetroVault

1. Download the `azahar-fastinterp-core` artifact and take
   `azahar-thread-wasm.data`.
2. Host a copy of the EmulatorJS **4.3.0-pre** `data/` directory (the version
   RetroVault is pinned to) and replace `data/cores/azahar-thread-wasm.data`
   with the built file.
3. Point a test game's `dataPath` at that hosted `data/` directory.

### Required core settings (important)

FastInterp is only selected when the CPU JIT is **off**. In Azahar 2127's
`core.cpp`:

- `use_cpu_jit = enabled` + no Dynarmic → **DynCom** (slow, current behavior)
- `use_cpu_jit = disabled` + `use_fastinterp = enabled` → **FastInterp**

So the game / test profile must set:

```json
{
  "coreOptions": {
    "citra_use_cpu_jit": "disabled",
    "citra_use_fastinterp": "enabled"
  }
}
```

Note that 2127 renamed several core options compared to the pinned core
(e.g. `citra_use_hw_shader_cache` → `citra_use_disk_shader_cache`,
`citra_cpu_scale` → `citra_cpu_clock_percentage`,
`citra_use_hw_shaders` → `citra_use_hw_shader`). RetroVault's Safari
shader-cache policy and the 3DS comparison-test profiles target the old
names and will need a follow-up update before this core is used outside a
controlled test.

## Status

First build is a feasibility check: whether FastInterp's computed-goto
dispatch loop compiles and runs under Emscripten 3.1.74, and whether the
upstream libretro frontend glue stays compatible with the EmulatorJS
4.3.0-pre frontend. Check the *Verify FastInterp* step output and the
build logs artifact.
