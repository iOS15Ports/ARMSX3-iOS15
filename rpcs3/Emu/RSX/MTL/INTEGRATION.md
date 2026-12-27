# ARMSX3: native Metal bring-up (iOS 15.5)

**Expected result: guest clears and display-buffer scanout, not game graphics.**
Metal can show a cached color target cleared by RSX or an image already in
guest local memory. Without draws or GPU-to-guest writeback, valid buffers can
still be black, stale or incomplete. `can_draw()` stays false, `emit_geometry()`
is empty and the backend advertises no optional capabilities. There are no
guest shaders, overlays, screenshot readback or calls into Vulkan/MoltenVK.

## Stage 3 status

Wired in source; an Apple build and device validation are still required.
Vulkan remains the iOS default. Choose **Settings → Renderer → Renderer →
Metal (experimental, clears and scanout)** and start a new session. The global and
per-game settings files store `Video` → `Renderer: Metal`, not the display
label. The product override no longer pins Vulkan on Metal builds, and the
title database cannot select a renderer. On iOS, old Null or OpenGL settings
fall back to Vulkan. Switch back to Vulkan for gameplay.

- `video_renderer::metal` is value 3. The config formatter supplies the parser
  and enum names. The RSX factory selects Metal only for an explicit request
  with `HAVE_METAL`; without it the factory resolves Metal to Null. Only iOS
  advertises a Metal view. Switching graphics APIs is not a live setting.
- `GameRenderView` already hosts `ArmsX3MetalView`. Its main-thread layout
  publishes pixel sizes and sets the backing `CAMetalLayer` drawable size.
  `ios_render::init_gs_render` passes `MTLGSRender::prepare_layer` through the
  UIKit bridge **before** creating the RSX thread, only for Metal. A preparation
  failure logs an error and selects Null for that boot, not a second presenter.
- The bridge retains the prepared layer until frame close. `display_output`
  forwards `native_metal_layer()`; `render_backend` already unwraps the output
  into a `GSFrameBase*`, so `on_init()` reads the frame directly. No UIKit
  lookup runs on RSX. `handle()` continues to return the view for MoltenVK.
- The renderer uses the base zero-initialized capabilities and empty context
  resources. `RSXDisplayEngine` calls `present_frame()` independently of draw
  eligibility. Skipped, inactive, detached, replaced or zero-size frames do
  not present. The iOS `flip()` callback handles accounting and the lifecycle
  hold, not another swap. Shutdown drains up to three outstanding submissions.

## Guest surfaces and clears

`core_renderer::clear` decodes RSX state and binds the framebuffer independently
of the draw gate. `on_framebuffer_bound` uses the resolved addresses, actual
pitches, target slots and clip dimensions in `rsx::framebuffer_layout`. It
records `gcm_framebuffer_info` for supported attachments. Only linear, single-
sample local surfaces are eligible. Skip overlapping active attachments, main
memory, swizzles, MSAA, float depth and unlisted formats. Addresses and pitches
must be texel-aligned and the last visible byte must fit in local memory.

| RSX surface | Private Metal texture | Clear interpretation |
| --- | --- | --- |
| A8R8G8B8, X8R8G8B8 (Z/O) | BGRA8Unorm | Normalized RGBA; X fixed to 0/1 |
| A8B8G8R8, X8B8G8R8 (Z/O) | RGBA8Unorm | Core already swapped R/B values and mask; X fixed to 0/1 |
| Z16 unsigned | Depth32Float | Core-normalized depth, no stencil |
| Z24S8 unsigned | Depth32Float_Stencil8 | Core-normalized depth and 8-bit stencil |

- `MTLSurface.h` keys by guest address, exact RSX format, width, height and
  pitch. A bind drops incompatible overlaps even if `ignore_change` is set.
  Unrelated buffers survive rotation between display addresses. Textures are
  allocated on the first supported clear. The least-recently-used cache holds
  at most 32 entries and 64 MiB, charging the larger of nominal and allocated
  bytes. A clear also limits its destination set to 64 MiB. Temporary scissor
  textures, uploads and resources retained by in-flight commands are additional.
- Full clears use a render pass with clear/store actions, no draw. Preserve a
  defined, unselected depth/stencil aspect with load/store. Track which
  channels are defined and which have a uniform value. Masked color clears
  can reuse uniform unselected channels; a first full RGB clear leaves A
  undefined if not selected. A partial stencil write mask requires known
  uniform stencil bits. Undefined alpha is never used as display opacity.
- RSX applies the viewport to draws, **not** clears. Intersect the decoded
  scissor with the surface. A load action cannot be restricted by setting an
  encoder scissor, so clear a region-sized texture and blit just that rectangle
  into an initialized target. The copy moves both aspects of packed depth/stencil.
  If preserving masked channels, stencil bits or pixels outside the rectangle
  needs unavailable contents, discard the affected entry rather than widening
  the clear. Empty regions and disabled masks do nothing.
- Context switches drop the bindings and cache. Memory notifications are
  coalesced atomically and applied on the RSX thread; DMA write barriers and
  blit destinations also invalidate overlaps. Swizzled blits drop the cache.
  `scaled_image_from_memory` returns false for the core CPU fallback. No
  guest blit acceleration, texture sampling from guest shaders, VM page
  protection, GPU readback or guest writeback is implemented. CPU blits and
  captures cannot read Metal-only clears. Direct CPU writes can bypass the
  hooks: three guest pixel samples (first, middle, last) detect some changes
  before color reuse, **not** arbitrary or concurrent writes.
- The empty render-pipeline map keys vertex and fragment IDs, attachment
  formats, blend and depth/stencil state. Add vertex layout, sample count and
  shader variants before using it for draws. The scanout compute pipeline is
  independent and never runs a guest program.

## Scanout contract

- `display_flip_info_t::buffer` is an index, not an address. Check both the
  bound context's eight-element array and its registered count before copying
  `RsxDisplayInfo`. Like `VKPresent.cpp`, interpret the offset as **local**
  RSX memory. There is no main-memory selector in a display descriptor. Offset
  zero is valid. Local tiling is transparent in `NV47/FW/context.cpp`.
- `MTLScanout.h` validates the original dimensions and word-aligned offset and
  pitch. Zero pitch means tightly packed at the registered width, before
  clipping to `avconf::video_frame_size()` (first eye only). Zero dimensions
  are rejected, including holes below the registered count. Conservative limits:
  4096 per dimension, 16 KiB guest pitch and a 32 MiB **CPU** snapshot. Compute the span
  through the last **visible** byte in 64 bits, without requiring final padding.
- Check the span against `local_mem_size` before passing its nonzero length
  to `rsx::get_address`. `vm::try_access(..., false)` checks readability
  and holds a VM range lock for the copy. No guest pointer survives the call.
  RSX reservation locks apply to main memory, not this range. The VM lock
  protects mappings, not against a guest concurrently repainting the buffer.
- Before AV configuration, use the A8R8G8B8-compatible XRGB default. Both
  supported AV formats are big-endian: bytes `X R G B` (X8R8G8B8) or `X B G R`
  (X8B8G8R8) become `B G R FF` for BGRA8Unorm. X is not transparency. Float
  and unknown formats fall back to clear. Warnings are limited to one per five
  seconds per presenter.
- Fit with `avconf::aspect_convert_region`. Look for a cached color target at
  the exact local address, visible dimensions, pitch and compatible AV order.
  Unscaled BGRA with known opaque alpha blits directly. Otherwise the MSL 2.4
  `fit_scanout` kernel reads logical RGB at nearest pixel centers and writes
  opaque BGRA to the slot texture. This handles scaling and RGBA conversion
  without a full guest snapshot or a geometry pass.
- On a miss, changed guest samples or unavailable conversion, use the stage 2
  CPU snapshot, byte reordering and scaling into the same device-aligned shared
  buffer texture. Invalid metadata or a failed upload selects dark blue, never
  the previous upload. Clear valid frames to black for letterboxing and blit
  the selected texture 1:1. Only Metal sets `framebufferOnly = NO`.
- Guest clears and flips share one queue and three per-slot permits. Each
  submission waits for its own slot before reuse or resize. Early exits
  release locally; only completion releases a committed slot. Command errors
  flag cache invalidation on the next submission. Only the CPU snapshot is
  shared synchronously between flips.

## Build on Apple

Follow `ios/BUILDING.md` from the repo root. After preparing dependencies:

```sh
bash ios/configure.sh ios-llvm
cmake --build ios/build/ios-llvm --target rpcs3_emu armsx3_bridge armsx3_ios_render
bash ios/scripts/collect-ios-archives.sh ios-llvm
```

Regenerate the app project and build with the same iOS 15.5 target. Apple
builds use Objective-C++23 for the core, with ARC on the presenter and iOS
frame bridge. The app already links Metal, QuartzCore and Foundation. The
presenter compiles its MSL 2.4 conversion kernel at initialization. No bundled
shader library or newer deployment target is required.

## Device validation and remaining work

Run `python3 ios/tests/test_metal_renderer.py` on a C++20 host. This exercises
selection, layout, clipping, byte order, scaling, surface keys, guest tags,
eviction, clear masks and pipeline keys, not the Apple SDK, VM or GPU.

Enable Metal API Validation on device. Select Metal, restart, and verify
`Guest clears and scanout ready (no draws)`. Use a guest CPU-written pattern with distinct
corner colors, zero X bytes and non-black padding. Flip alternating buffers in
both AV orders. Verify orientation, colors, opaque output and centered black
bars. Capture a valid frame: one clear/store pass, zero draws, one blit and one
present. An invalid descriptor should produce blue with no blit and recover on
the next valid flip. Exercise more than three missed drawables, rotation,
background/resume and shutdown with all slots busy. Check global and per-game
selection and reboot back to Vulkan. Replacing the view mid-session still
requires a new boot; only resizing the existing layer is supported.

Then clear a linear A8R8G8B8 target and Z24S8, change one channel, clear a
scissored rectangle, and flip the same registered target. Inspect preserved
pixels and separate depth/stencil clears in GPU capture. Expect no draws, a
direct blit for opaque 1:1 BGRA, and compute plus blit for a scaled, translucent
or A8B8G8R8 target. Change pitch, resize, issue a DMA overwrite and flip a
different CPU-written buffer to check fallback. Stress eviction and profile
memory usage, alignment, GPU conversion and CPU scaling on older devices.
Stereo composition, gamma/range correction and interlace handling remain open.

Rough effort for one engineer familiar with RSX and Metal, not game compatibility estimates:

| Stage | Exit criterion | Effort |
| --- | --- | --- |
| Bring-up | Apple build, device smoke test, lifecycle and GPU capture | 2–4 days |
| Textures | Validate guest texture uploads, swizzles and samplers beyond linear display scanout | 2–4 weeks |
| Surfaces | Track color/depth aliases and cache invalidation; pass guest clear, blit and readback tests | 3–6 weeks |
| Shaders | Decompile a vertex/fragment subset to MSL 2.4; validate bindings, constants and output | 4–8 weeks |
| Geometry and pipeline cache | Cache by shader pair, layout, formats, samples and blend state; pass indexed triangle tests before enabling draws | 3–6 weeks |
| Compatibility | Validate synchronization, queries, MSAA and memory pressure against captures; enable each flag only after tests | 6–12+ weeks |
