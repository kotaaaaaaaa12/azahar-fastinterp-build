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

Done (RetroVault 2.24.0, 2026-12-04): RetroVault hosts a pruned mirror of
the EmulatorJS **4.3.0-pre** `data/` directory in its own static assets
(`assets/ejs/4.3.0-pre/data/`), with only `cores/azahar-thread-wasm.data`
replaced by this build. The private 3DS comparison test has a `fastinterp`
condition that points the player at that mirror; normal play still uses
the pinned CDN runtime. The binary payloads are stored base64-encoded
(split into `.b64.NNN` parts) and decoded during RetroVault's deploy
build. To update the core: download the `azahar-fastinterp-core`
artifact, re-encode `azahar-thread-wasm.data`, and replace the parts.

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

Working (2026-12-04). After eight runs the build produces a core with
**zero missing runtime functions** (the pinned EmulatorJS core has none
either) and FastInterp included; it is deployed in RetroVault 2.24.2's
3DS comparison test. Fixes that were needed, all in `patch-azahar.py` or
`cores.json`:

1. `tsl::robin_map` fallback for generic builds (upstream only defines
   it via dynarmic, which wasm never adds).
2. LibreSSL `arc4random.h`: route `__EMSCRIPTEN__` to the Linux hooks.
3. `-Wno-c++11-narrowing` for wasm32 (u64 → size_t braced-init errors).
4. Rename LibreSSL's `MD5_Init/Update/Final` to `azahar_MD5_*` via `-D`
   flags: they collided with RetroArch's own libretro-common MD5 at the
   final link. (Excluding the LibreSSL archives instead linked fine but
   aborted at runtime with `missing function: OPENSSL_init_ssl`.)
5. Add `arm/dynarmic/arm_tick_counts.cpp` to the FastInterp sources:
   FastInterp calls `Core::TicksForInstruction`, but upstream compiles
   that file only on x86_64/arm64.
6. Make `SetCurrentThreadName` a no-op on Emscripten (no
   `pthread_setname_np`).

Runtime requirement reminder: FastInterp needs
`citra_use_cpu_jit=disabled` + `citra_use_fastinterp=enabled`, and the
2127 option names (`citra_use_disk_shader_cache`, `citra_use_hw_shader`,
`citra_enable_touch_touchscreen`, `citra_cpu_clock_percentage`).
