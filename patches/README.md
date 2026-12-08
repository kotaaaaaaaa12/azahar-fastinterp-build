# Azahar patches

Unified diffs applied to the pristine Azahar 2127.1 tree by
`../patch-azahar.py` (a thin applier: `git apply` each file in
name order, skipping ones already applied). Edit these text
files directly; keep the numbered history below in sync.

- `00-libressl.patch` — arc4random hooks for Emscripten (submodule).
- `01-core.patch` — build fixes, heap/stack fixes, diagnostics.
- `02-gl-port.patch` — OpenGL-to-WebGL2 port (renderer_opengl
  plus the mouse tracker guard).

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
25. GL port, stage 9. Stage 8 survived jetsam and ran Youkai
    Watch at ~30 FPS (26-33) for 62 s, but with triangular
    garbage over the picture: the stage-5 indexed-draw patch
    had eaten the `else` of the draw branch, so every indexed
    draw also issued a non-indexed glDrawArrays over the same
    vertex buffer (plus a duplicated index_buffer.Map line).
    Both fixed. Blit-helper uniforms (tex_scale/tex_offset/
    scale) are now set by name instead of literal locations,
    which the shader rewrite no longer guarantees.
26. GL port, stage 10. Stage 9 removed the triangular garbage
    but FPS fell back to ~15 in the same intro. The only hot
    change was blit uniforms resolved by name on every blit:
    glGetUniformLocation plus glGetIntegerv and two program
    switches per uniform, twice per SetParams. Locations are
    now cached per program, and a set whose value is unchanged
    (the common case, same surface every frame) is skipped
    entirely. CreateProgram force-sets its defaults so a reused
    program handle cannot inherit stale cached values.
27. GL port, stage 11 (diagnostic). Four-condition comparison
    (CPU 100/50/25% and 50% with accurate mul off) showed
    intro medians 31.9/32.9/41.8/31.4 FPS, but every run
    page-reloaded after ~150 s at ~1.1 GB heap and the diary
    selection screen fell to ~11 FPS at every clock. Perf
    counters (draws, blits, stream/texture upload bytes,
    programs linked) are beaconed as PERF-d-b-u-t-p per-frame
    averages every 300 frames to attribute the diary scene.
28. GL port, stage 12. Stage 11 counters: draws ~0-5/frame,
    blits 0, programs linked stuck at 19, stream uploads
    small — but texture uploads of 273-819 KB per frame.
    CopyTextures and Surface::CopyHandle were still skipped
    on Emscripten (no glCopyImageSubData), leaving copied
    surfaces stale and the cache re-uploading them from the
    CPU every frame. Both now copy through an FBO blit, and
    the PERF beacon gains a cumulative copies field (-c).
29. GL port, stage 13 (diagnostic). Stage 12 result: the
    copies counter stayed at 0 for the whole run — texture
    copies are never used by this game, so the 273-819
    KB/frame uploads are genuine surface uploads. The PERF
    beacon gains download counters (-w<count>-<KB/frame>):
    Surface::Download falls back to FBO glReadPixels, a
    pipeline stall per call, and is the next suspect for
    the diary scene's ~11 FPS.
30. GL port, stage 14 (diagnostic). Stage 13 result:
    downloads also stayed at 0 — every GL-side counter
    (draws, blits, copies, downloads) is near zero while
    texture uploads remain 300-800 KB/frame. A second
    beacon, PERF2, now reports wall time per frame in
    tenths of a millisecond: r = emulation RunLoop,
    u = surface upload, d = rasterizer draw, p = present.
31. GL port, stage 15 (diagnostic). Stage 14 result: the
    RunLoop takes 2.9-8.4 ms per frame while uploads take
    ~0.05 ms, draws ~0.2 ms and present ~0 — the core side
    fits in a 60 FPS budget, so the missing frame time is
    outside the RunLoop. PERF3 adds the retro_run period
    (start to start) and body time; period minus body is
    time the frontend spends between core calls.
32. GL port, stage 16 (diagnostic). Site-side tests ruled
    out presenting (quarter-resolution canvas, stage
    2.24.36) and VSync (setVSync(0), 2.24.37): the
    period/body split did not move. PERF4 adds a period
    histogram per 300-frame window (buckets <8, 8-17,
    17-25, 25-40, 40-80, >80 ms) to tell steady pacing
    apart from periodic stalls.
33. GL port, stage 17 (diagnostic). Stage 16 histogram:
    frame periods are bimodal — about half the frames are
    fast (<17 ms) and the rest stall at 25-80+ ms, which
    is not steady pacing. LibRetro::SubmitAudio now drops
    all samples on Emscripten, to test whether frontend
    audio-sync waits are the stalls. The game will be
    silent in this build.
34. GL port, stage 18. Audio restored: the silent build
    changed nothing, so audio-sync waits are ruled out.
    cores.json requireThreads is flipped to false so the
    workflow also links the unthreaded azahar-wasm.data:
    the threaded core runs RetroArch in a worker and the
    frame stalls live in the worker/main-thread handoff,
    so removing the handoff is the next test. (Note:
    build.sh's cmake path only ever built the threaded
    .bc; the unthreaded link may fail — check the
    artifact for azahar-wasm.data.)
