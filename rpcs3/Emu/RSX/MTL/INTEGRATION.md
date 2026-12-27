# ARMSX3: native Metal bring-up (iOS 15.5)

**Expected result: pixels already written to a guest display buffer.** A valid
but unwritten buffer can be black or stale. A missing, unsupported or unreadable
buffer produces the dark blue fallback clear, not the previous upload. This is
scanout only: `can_draw()` is false and `emit_geometry()` does nothing. There
are no guest draws, GPU surface cache, shaders, overlays or screenshot readback.
This path does not use Vulkan or MoltenVK.

## Stage 2 status

Wired in source; an Apple build and device validation are still required.
Vulkan remains the iOS default. Choose **Settings → Renderer → Renderer →
Metal (experimental, scanout only)** and start a new session. The global and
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
  not submit. The iOS `flip()` callback handles accounting and the lifecycle
  hold, not another swap. Shutdown drains up to three outstanding submissions.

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
  4096 per dimension, 16 KiB guest pitch and a 32 MiB snapshot. Compute the span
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
- Use `avconf::aspect_convert_region` on the acquired drawable size. The CPU
  combines channel reordering and nearest-neighbor scaling at pixel centers
  into a shared, buffer-backed Metal texture with device-aligned row pitch.
  This avoids a second conversion pass or a shader. Metal clears the drawable
  to opaque black for letterboxing, then blits the fitted texture 1:1. Only the
  Metal boot sets `framebufferOnly = NO` so the drawable can receive a blit.
- Each of three upload slots has its own permit. Reuse or resize only after
  that slot's completion, never just because another slot became free. Early
  exits return the permit locally; a committed command returns it in its
  completion block. Only the CPU snapshot is shared between flips.

## Build on Apple

Follow `ios/BUILDING.md` from the repo root. After preparing dependencies:

```sh
bash ios/configure.sh ios-llvm
cmake --build ios/build/ios-llvm --target rpcs3_emu armsx3_bridge armsx3_ios_render
bash ios/scripts/collect-ios-archives.sh ios-llvm
```

Regenerate the app project and build with the same iOS 15.5 target. Apple
builds use Objective-C++23 for the core, with ARC on the presenter and iOS
frame bridge. The app already links Metal, QuartzCore and Foundation. No
shader library is required. Keep future shaders compatible with MSL 2.4.

## Device validation and remaining work

Run `python3 ios/tests/test_metal_renderer.py` on a C++20 host. This exercises
selection, layout validation, clipping, padded rows, channel order and scaling,
not the Apple SDK, VM or GPU.

Enable Metal API Validation on device. Select Metal, restart, and verify
`Guest scanout presenter ready`. Use a guest CPU-written pattern with distinct
corner colors, zero X bytes and non-black padding. Flip alternating buffers in
both AV orders. Verify orientation, colors, opaque output and centered black
bars. Capture a valid frame: one clear/store pass, zero draws, one blit and one
present. An invalid descriptor should produce blue with no blit and recover on
the next valid flip. Exercise more than three missed drawables, rotation,
background/resume and shutdown with all slots busy. Check global and per-game
selection and reboot back to Vulkan. Replacing the view mid-session still
requires a new boot; only resizing the existing layer is supported.

Profile VM copy time, CPU scaling and memory pressure at high drawable sizes.
Validate linear texture alignment and blits on the oldest supported devices.
There is no stereo composition, gamma/range correction, interlace handling or
GPU-rendered surface synchronization. The latter is required before any
future host render-target cache can be used as a scanout source.

Rough effort for one engineer familiar with RSX and Metal, not game compatibility estimates:

| Stage | Exit criterion | Effort |
| --- | --- | --- |
| Bring-up | Apple build, device smoke test, lifecycle and GPU capture | 2–4 days |
| Textures | Validate guest texture uploads, swizzles and samplers beyond linear display scanout | 2–4 weeks |
| Surfaces | Track color/depth aliases and cache invalidation; pass guest clear, blit and readback tests | 3–6 weeks |
| Shaders | Decompile a vertex/fragment subset to MSL 2.4; validate bindings, constants and output | 4–8 weeks |
| Geometry and pipeline cache | Cache by shader pair, layout, formats, samples and blend state; pass indexed triangle tests before enabling draws | 3–6 weeks |
| Compatibility | Validate synchronization, queries, MSAA and memory pressure against captures; enable each flag only after tests | 6–12+ weeks |
