# ARMSX3: native Metal bring-up (iOS 15.5)

**Expected result: a solid dark blue frame on each flip, not game graphics.**
The pass clears a BGRA8 drawable, stores it and schedules presentation. It ignores
the guest flip buffer. `can_draw()` is false; `emit_geometry()` does nothing.
The other optional draw, framebuffer, clear, sampler and post-present hooks use
the base defaults. The capability flags describe implemented RSX paths, not what
the Apple GPU could do. This path does not use Vulkan or MoltenVK.

## 1. Place the files and check the fork

Copy `MTLGSRender.h` and `MTLGSRender.mm` into `rpcs3/Emu/RSX/MTL/`. From the
fork root, locate the matching declarations and registration sites:

```sh
rg -n 'class render_backend|struct backend_configuration|create_context_resources|can_draw\(|present_frame\(' rpcs3/Emu/RSX/{Core,Null}
rg -n 'enum class video_renderer|video_renderer::vulkan|NullGSRender|resolve_render_backend_type' rpcs3
rg -n 'display_output|GSFrameBase|display_handle_t|CAMetalLayer|layerClass' .
```

The fork and Apple SDK aren't included here. Compare `Core/RSXRenderBackend.h`
and `Null/NullGSRender.{h,cpp}` with the overrides before building. Check the
`can_draw()` const qualifier, whether `rsx::context_resources` is directly
constructible (otherwise use Null's empty resource implementation), and any
fork-specific capability fields with non-false defaults. Keep `override` so the
compiler catches drift. `native_metal_layer()` below is a **new bridge**, not
an assumed upstream API.

## 2. Register and select Metal

1. In `rpcs3/Emu/system_config_types.h`, append `metal,` after `vulkan,` in
   `enum class video_renderer` without renumbering other entries. Keep the enum
   stable on all targets. In the `video_renderer` formatter (look in
   `rpcs3/Emu/system_config_types.cpp`), add `case video_renderer::metal: return "Metal";`.
   Extend any separate parser, allowed-value list or last-value bound as well.
2. In `rpcs3/Emu/RSX/Core/RSXRendererFactory.cpp`, add the guarded include and
   the construction case alongside Null, using the same context, output and
   ownership convention as Null. For a `unique_ptr` factory:

   ```cpp
   #ifdef HAVE_METAL
   #include "Emu/RSX/MTL/MTLGSRender.h"
   #endif
   ```

   ```cpp
   #ifdef HAVE_METAL
   case video_renderer::metal:
       return std::make_unique<MTLGSRender>(ctx, output);
   #endif
   ```

3. In `rsx::resolve_render_backend_type`, return `video_renderer::metal` for
   explicit Metal selection under `HAVE_METAL`. Otherwise route that value to
   the existing unsupported-renderer fallback (or `video_renderer::null`).
   Apply the same guard to any availability switch. Don't change auto-selection.
4. In the iOS GPU settings picker, add **Metal (experimental – clear only)**
   next to Vulkan when `HAVE_METAL` and the Metal view bridge are available.
   Map it to `video_renderer::metal`, not a picker index. Persist the canonical
   string `Metal` via `g_cfg.video.renderer` (`Video` → `Renderer: Metal` in
   YAML). Hide Vulkan adapter controls for Metal. Recreate the view and renderer
   on a switch; do not let two presenters use the same layer. If the frontend is
   Swift, expose availability via the existing configuration bridge.

## 3. Hand off the layer

Trace `render_backend(ctx, output)` to the type of `m_frame`. Check
`Core/RSXDisplayOutput.h` and `GSFrameBase.h`: does `display_output` wrap the
frame, implement it, or expose a native handle through `handle()`? Check the
actual handle alternative; a window, `UIView*` or plain `CALayer*` is **not**
a `CAMetalLayer*`. If a layer accessor already exists, use it at the one call
in `on_init()` instead of adding another one.

1. On the main thread use a dedicated visible `UIView` subclass. In its `.mm`
   implementation import UIKit and `<QuartzCore/CAMetalLayer.h>` and add:

   ```objc
   + (Class)layerClass { return [CAMetalLayer class]; }

   - (void)layoutSubviews
   {
       [super layoutSubviews];
       CAMetalLayer* layer = (CAMetalLayer*)self.layer;
       CGFloat scale = self.contentScaleFactor;
       layer.contentsScale = scale;
       layer.drawableSize = CGSizeMake(round(self.bounds.size.width * scale),
                                       round(self.bounds.size.height * scale));
   }
   ```

2. Before starting RSX, lay out the view and call the following in the iOS
   frame's Objective-C++ setup method. Include `MTLGSRender.h` and declare
   `void* m_native_layer = nullptr;` on the frame. Keep the view strongly owned
   by the host. If preparation fails, report the error and abort Metal startup.

   ```objc
   [view layoutIfNeeded];
   void* layer = (__bridge void*)view.layer;
   if (!MTLGSRender::prepare_layer(layer))
       return false;
   m_native_layer = layer;
   ```

3. Add `virtual void* native_metal_layer() const noexcept { return nullptr; }`
   to the public frame interface alongside `handle()`. Override it on the iOS
   frame with `void* native_metal_layer() const noexcept override { return m_native_layer; }`.
   If `m_frame` is a `display_output` wrapper, add a public method of the same
   signature there that forwards to its frame, returning `nullptr` if absent.
   If the backend stores the output under another name, adjust the lookup in
   `on_init()`. Do not query UIKit or synchronously dispatch to the main queue
   from this getter. `__bridge` transfers no ownership; ARC retains the layer
   in the backend state after initialization.
4. Serialize `on_init()`, status checks, flips and `on_shutdown()` on the RSX
   owner thread. Check status **after** init; `lost` means no ready state.
   Keep display flips independent of `can_draw()`. If the host's `flip()` also
   does accounting, retain that notification without a second buffer swap.
   Pause submissions before backgrounding. Stop flips and drain via
   `on_shutdown()` before detaching or replacing the view; clear the borrowed
   pointer only then. Prepare the new layer before reinitializing.

## 4. Build on Apple

Enable Objective-C++ at file scope in the top-level `CMakeLists.txt` after
`project()` and before adding the emulator and frontend subdirectories:

```cmake
if(APPLE)
    enable_language(OBJCXX)
endif()
```

In `rpcs3/Emu/CMakeLists.txt`, beside the `rpcs3_emu` RSX source list, outside
the Vulkan and OpenGL conditionals, add:

```cmake
if(APPLE)
    target_sources(rpcs3_emu PRIVATE RSX/MTL/MTLGSRender.h RSX/MTL/MTLGSRender.mm)
    target_compile_definitions(rpcs3_emu PUBLIC HAVE_METAL=1)
    set_source_files_properties(RSX/MTL/MTLGSRender.mm PROPERTIES
        COMPILE_OPTIONS "-fobjc-arc;-fblocks;-Werror=unguarded-availability-new"
        SKIP_PRECOMPILE_HEADERS ON)
    set_target_properties(rpcs3_emu PROPERTIES OBJCXX_STANDARD 20 OBJCXX_STANDARD_REQUIRED YES)
    find_library(METAL_FRAMEWORK Metal REQUIRED)
    find_library(QUARTZCORE_FRAMEWORK QuartzCore REQUIRED)
    find_library(FOUNDATION_FRAMEWORK Foundation REQUIRED)
    target_link_libraries(rpcs3_emu PRIVATE
        ${METAL_FRAMEWORK} ${QUARTZCORE_FRAMEWORK} ${FOUNDATION_FRAMEWORK})
endif()
```

Match the fork's C++ standard if higher than C++20. Compile the iOS bridge with
ARC too; keep UIKit on the app target. Ensure the app links `rpcs3_emu` and
inherits `HAVE_METAL`. For a manually linked archive add `-framework Metal
-framework QuartzCore -framework Foundation` to the final link. Keep the Metal
option hidden on Apple hosts without a view bridge.

Add these settings to the fork's existing iOS toolchain/preset, for example:

```sh
cmake -S . -B build-ios -G Xcode -DCMAKE_SYSTEM_NAME=iOS \
  -DCMAKE_OSX_SYSROOT=iphoneos -DCMAKE_OSX_ARCHITECTURES=arm64 \
  -DCMAKE_OSX_DEPLOYMENT_TARGET=15.5
cmake --build build-ios --config Debug --target rpcs3_emu
```

Build and sign the app with the same deployment target. No shader library is
needed for a load-action clear. For future shaders select `MTLLanguageVersion2_4`
on `MTLCompileOptions` or `-std=ios-metal2.4` for offline `metal` compilation,
not for Clang's `.mm` files. Do not require iOS 16 APIs.

## 5. Smoke test and roadmap

Enable Metal API Validation on a device. Select Metal, restart, and verify
`Clear-only presenter ready` and a dark blue screen on flips. Capture one
frame: one clear/store pass, zero draws, one present. Rotate, background and
resume, then switch away and back. Exercise more than three failed drawable
acquisitions followed by valid flips: there should be no semaphore stall.
Check that the saved selection round-trips and a non-Apple build still works.

Rough effort for one engineer familiar with RSX and Metal, not game compatibility estimates:

| Stage | Exit criterion | Effort |
| --- | --- | --- |
| Bring-up | Device smoke test, lifecycle, replace `fprintf` with `rsx_log` | 2–4 days |
| Textures and scanout | Upload pitched guest buffers, handle endianness, swizzles and samplers; show a test image | 2–4 weeks |
| Surfaces | Track color/depth aliases and cache invalidation; pass guest clear, blit and readback tests | 3–6 weeks |
| Shaders | Decompile a vertex/fragment subset to MSL 2.4; validate bindings, constants and output | 4–8 weeks |
| Geometry and pipeline cache | Cache by shader pair, layout, formats, samples and blend state; pass indexed triangle tests before enabling draws | 3–6 weeks |
| Compatibility | Validate synchronization, queries, MSAA and memory pressure against captures; enable each flag only after tests | 6–12+ weeks |
