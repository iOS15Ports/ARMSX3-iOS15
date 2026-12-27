# ARMSX3: native Metal bring-up (iOS 15.5)

**Expected result: a solid dark blue frame on each flip, not game graphics.**
The pass clears a BGRA8 drawable, stores it and schedules presentation. It ignores
the guest flip buffer. `can_draw()` is false; `emit_geometry()` does nothing.
The other optional draw, framebuffer, clear, sampler and post-present hooks use
the base defaults. The capability flags describe implemented RSX paths, not what
the Apple GPU could do. This path does not use Vulkan or MoltenVK.

## Stage 1 status

Wired in source; an Apple build and device validation are still required.
Vulkan remains the iOS default. Choose **Settings → Renderer → Renderer →
Metal (experimental, clear only)** and start a new session. The global and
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

Enable Metal API Validation on a device. Select Metal, restart, and verify
`Clear-only presenter ready` and a dark blue screen on flips. Capture one
frame: one clear/store pass, zero draws, one present. Rotate, background and
resume, then switch away and back. Exercise more than three failed drawable
acquisitions followed by valid flips: there should be no semaphore stall.
Check global and per-game selection, and confirm Vulkan still renders after
a restart. Replacing the view object mid-session requires a new boot; only
resizing the existing layer is supported. Guest scanout, readback, overlays,
textures, shaders and geometry are not implemented by this backend.

Rough effort for one engineer familiar with RSX and Metal, not game compatibility estimates:

| Stage | Exit criterion | Effort |
| --- | --- | --- |
| Bring-up | Apple build, device smoke test, lifecycle and GPU capture | 2–4 days |
| Textures and scanout | Upload pitched guest buffers, handle endianness, swizzles and samplers; show a test image | 2–4 weeks |
| Surfaces | Track color/depth aliases and cache invalidation; pass guest clear, blit and readback tests | 3–6 weeks |
| Shaders | Decompile a vertex/fragment subset to MSL 2.4; validate bindings, constants and output | 4–8 weeks |
| Geometry and pipeline cache | Cache by shader pair, layout, formats, samples and blend state; pass indexed triangle tests before enabling draws | 3–6 weeks |
| Compatibility | Validate synchronization, queries, MSAA and memory pressure against captures; enable each flag only after tests | 6–12+ weeks |
