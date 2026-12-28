# ARMSX3: native Metal bring-up (iOS 15.5)

**Expected result: guest clears, limited triangles with or without 2D textures, and scanout.**
Metal can draw into a matching, previously cleared color target and display
it, or show an image already in guest local memory. Unsupported draws are
skipped, not handed to Vulkan. Unsupported shaders and textures or missing GPU-to-guest
writeback can still leave frames blank, stale or incomplete. There are no
overlays, screenshot readback or calls into Vulkan/MoltenVK.

## Stage 6 status

Wired in source; an Apple build and device validation are still required.
Vulkan remains the iOS default. Choose **Settings → Renderer → Renderer →
Metal (experimental, limited textured draws)** and start a new session. The global and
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
- No optional hardware capabilities are enabled. Metal uses empty context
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
  guest blit acceleration, sampling of render targets, VM page
  protection, GPU readback or guest writeback is implemented. CPU blits and
  captures cannot read Metal-only clears or draws. Direct CPU writes can bypass the
  hooks: three guest pixel samples (first, middle, last) detect some changes
  before color reuse, **not** arbitrary or concurrent writes.
- The scanout compute pipeline is independent of guest shaders.

## Guest shaders

`core_renderer::begin()` binds the framebuffer and `begin_draw()` starts a
fresh candidate. The draw command and range are not complete until END.
`core_renderer::should_skip_draw()` calls `can_draw()` there. Metal alone sets
`resolves_own_programs`: the core still decodes draw state and resolves pipeline
flags, but skips `resolve_programs()` and its unbounded second walk of guest FP
memory. Metal resolves its own fragment bindings from the registers and
translated program, not `ctx.program` or the core sampler descriptors.
It takes VP words from `transform_program_start()`
through at most the end of the 544-slot transform store. FP must be 16-byte
aligned and local. Copy at most 4096 bytes (256 slots including literals),
rounded down at the local-memory limit, with `vm::try_access`. No guest pointer
is cached. This is a snapshot, not synchronization against concurrent writes.

`MTLShader` takes spans of native VP words or raw FP guest words plus state.
It uses the RSX program headers' field definitions and opcodes. FP words swap
the bytes within each halfword; any literal source on a non-flow instruction,
even on NOP, consumes **one** extra 16-byte slot. A complete END is mandatory.
Only linear, unconditional programs are supported. Percentages count named
opcode slots in `RSXVertexProgram.h` and `Assembler/FPOpcodes.h`, including
NOP, excluding holes and the two emulator-only OR16 opcodes. They measure
neither instruction variants nor game compatibility.

| Engine | Accepted | Named slots |
| --- | --- | --- |
| VP vector | NOP, MOV, MUL, ADD, MAD, DP3, DP4, MIN, MAX, FRC, FLR | 11/24 (45.83%) |
| VP scalar | NOP only | 1/21 (4.76%) |
| FP | NOP, MOV, MUL, ADD, MAD, DP3, DP4, MIN, MAX, FRC, FLR, TEX, TXP | 13/67 (19.40%) |

- `rsx_vertex`: float4 `[[attribute(n)]]` for each used input 0–15. VP R0–31,
  direct constants 0–467, vector masks, swizzle, abs/negate, saturation and
  simultaneous temp/result writes. ADD uses sources 0 and **2**, FP ADD 0 and 1.
  Require all four position lanes in o0. Apply the RSX scale/offset matrix
  once to the final homogeneous position, after masked output writes.
- Enabled o1/o2 → COL0/1, o7–o15 → TEX0–8. The `varyings` mask and `[[user(vN)]]`
  use FP attribute numbers 1, 2 and 4–12. Partial varyings start at (0,0,0,1).
  FP clamps color inputs. A 2D coordinate override is accepted only when the
  instruction reads neither Z nor W after swizzling.
- `rsx_fragment`: same arithmetic modifiers, one full RGBA export from R0 or
  H0 to `[[color(0)]]`. All FP temps must use the selected width, indices 0–47.
  Compute in float and round H writes through `half4`; no bit-exact precision,
  NaN or denormal guarantees. Undefined temp lanes, mixed widths, conditional
  execution, CC updates, indirect addressing, flow control, kill, depth exports,
  extra scaling and precision modifiers are rejected.
- Both stages reserve `[[buffer(0)]]` when constants are used. Pack float4s
  in `constant_offsets` order, byte offsets into the transform constant file
  or the original FP snapshot (same halfword swap for FP data). Each draw
  uploads the current values, including when both functions and the render
  pipeline were cached. `texture_samplers` is a direct
  mask: unit N uses both `[[texture(N)]]` and `[[sampler(N)]]`, N=0–15.
  TEX samples normalized XY; TXP samples XY/W after source modifiers and
  swizzling. Both use `texture2d<float>.sample` with implicit derivatives.
  TXP needs the projected W lane even if the destination mask only writes X.
  TXD, TXL, TXB, bump, expand and vertex sampling are unsupported.
- On a miss `newLibraryWithSource` compiles MSL 2.4 synchronously on the RSX
  thread; `newFunctionWithName` must also succeed. A 64-entry per-device LRU
  retains libraries, functions and layouts or negative results until eviction
  or shutdown. Match the stage, instruction hash and state **and** compare
  the canonical words/state; literal values and trailing bytes are not code.
  Each new entry receives a renderer-local serial; a hash collision or an
  evicted and recompiled function cannot select another pair's pipeline.

## Fragment textures and samplers

`MTLTexture.h` validates the raw NV4097 state without throwing on bad enums.
Only FP-referenced units need to be enabled and supported. Require normalized
local 2D, no cube or stored border (`BORDER_COLOR` bit set), identity remap
`0xAAE4`, **one declared level**, minimum LOD and bias zero, 1× anisotropy
and no aniso bias, signed conversion, gamma, expansion or alpha kill. Reject
main memory, render-target feedback and any overlap with a cached GPU surface.
No sampling from a placeholder image or a previous draw's bindings.

| Guest format | Linear (`LN`) | Packed (`SZ`) | CPU conversion to BGRA8Unorm |
| --- | --- | --- | --- |
| A8R8G8B8 | Pitched texel rows | Power-of-two dimensions, rectangular Morton order, X bit first | `A R G B` → `B G R A`, preserving alpha |
| DXT1 | Pitched 8-byte blocks | Tight block rows | BC1 including transparent selectors |
| DXT23 (DXT3) | Pitched 16-byte blocks | Tight block rows | BC2 explicit 4-bit alpha |
| DXT45 (DXT5) | Pitched 16-byte blocks | Tight block rows | BC3 interpolated alpha |

- Like `Common/TextureUtils.cpp`, 2D DXT does **not** interleave block
  addresses or byte-swap endpoints. Round up to whole 4×4 blocks, decode
  with the repo's `3rdparty/bcdec/bcdec.hpp` and clip edge blocks. Packed
  layouts ignore the pitch register. No native BC requirement: the app's
  `ThemeSceneRenderer.supportsBC` checks `supportsBCTextureCompression` only
  from iOS 16.4. Use CPU decode on every device for the iOS 15.5 path.
- Require 1–4096 texels per axis, block-aligned address and pitch, pitch
  from one full row through 16 KiB. Bound the local span through the last
  visible block in 64 bits, including intervening padding. Each draw has
  separate 32 MiB source and decoded budgets summed over referenced slots.
  `vm::try_access` snapshots the entire span even on a cache hit. Exact byte
  comparison catches direct guest changes between snapshots; no protection
  against writes racing a copy or made after it without notification.
- A separate 32-entry, 64 MiB LRU keys by address, base format, width,
  height, effective pitch and layout. Charge the saved source plus the
  larger of nominal and allocated texture bytes. On a miss, `replaceRegion`
  fills level 0 of a new shared shader-read texture; never mutate a texture
  referenced by an in-flight draw. The reusable guest snapshot, temporary
  decode and resources retained by commands are outside the LRU budget.
  Overlapping replacements and framebuffer binds evict entries. Use the
  surface invalidation hooks for notifications, DMA, blits, context changes
  and command errors. This cannot recover GPU-only contents after eviction.
- Samplers are cached per device by S/T wrap and independent min/mag filters
  (at most 36 keys). Map wrap → repeat, mirror → mirror repeat, clamp and
  clamp-to-edge → clamp-to-edge as in Vulkan. Reject border and mirror-once
  modes. Use nearest or linear; a mip minifier with only one level keeps
  its within-level filter. No convolution, mip filtering or mip generation.
- Shader and PSO keys do not depend on guest addresses or sampler values.
  A draw must upload **every** required texture/sampler pair, including
  sparse slots. Recheck the exact cached textures after taking the queue
  permit and applying invalidations, then bind at the original indices with
  `setFragmentTexture` and `setFragmentSamplerState`. If a binding was
  replaced, evicted or invalidated, skip rather than commit stale geometry.

## Draw gate and submission

`can_draw()` prepares one complete draw on the RSX thread. It returns true
only for a shown frame, a valid, unchanged draw framebuffer, a compiled pair
with matching varyings, nonempty VP inputs and exactly one FP color export,
the following state, and successful pipeline creation and data uploads.
`MTLDraw.h` contains the host-testable conversions and state checks.

| Input | Accepted for execution |
| --- | --- |
| Clause | One nonempty array or indexed range, no immediate/push data, instancing or primitive barriers. No indexed restart. At most 32,768 elements and 32,768 vertices in the fetched span. |
| Topology | Complete triangle lists and triangle strips are native. Fan `(0,i,i+1)` and quad `(0,1,2,2,3,0)` expansion follows `Common/BufferUtils.cpp`. At least three elements, no trailing partial primitives. |
| Arrays | Every used input must be enabled, local and backed by an array. Frequency 0/1, no modulo, stride zero repeats one value; otherwise stride must cover all lanes. Float32, float16, SNORM16, SINT16 and UNORM8 with 1–4 lanes; UINT8 with 4. No CMP or register fallback. |
| Indices | Aligned local big-endian U16/U32. Apply `first` in elements, rebase to the minimum, use the RSX 20-bit base index for the vertex window. Reject raw indices above 20 bits or a wrapping window. Non-indexed ranges use `first` directly. |
| Textures | No vertex sampling. The uploaded mask must exactly match the FP binding mask; zero for an untextured draw. See the fragment texture matrix. |
| Targets | Only linear single-sample A8R8G8B8 or A8B8G8R8 in slot A. Exact Stage 3 cached texture, RGB and all written channels already defined. Depth testing requires matching initialized Z16 or Z24S8 depth. No implicit clear/import or depth-only draws. |
| Raster | Smooth filled faces, cull off/front/back, CW or CCW. Normal depth clip `[0,1]`, finite transform, zero surface and window origins, covering window clip of type zero, nonempty resolved scissor. No depth clamp, ignore-W, bounds, fill offset, polygon smoothing/stipple, point sprites, user planes or two-sided lighting. |
| Output | Nonempty RGBA write mask. Blend off or ADD for both RGB and alpha with separate factors from zero, one, source alpha and its inverse. Depth off without a depth attachment, or any of the eight compares with writes on/off. Stencil testing, alpha test, logic ops, dithering, sRGB, MSAA, alpha-to-coverage/one and partial sample masks are rejected. |

- Compute vertex addresses with `get_vertex_offset_from_base` (28 bits),
  then bound each strided span through its last used byte in 64 bits. Copy
  with `vm::try_access`, never dereference guest pointers. Reject any FP
  snapshot, index or vertex stream overlapping a cached GPU surface. Limit
  aggregate vertex reads to 16 MiB. Expand attributes in ascending input
  order into a per-draw shared buffer of float4s (at most 8 MiB) at vertex
  slot 1. The vertex descriptor maps original attribute numbers to the packed
  offsets. Converted/generated indices are native U32 (under 384 KiB).
- Vertex slot 2 holds the 64-byte `fill_scale_offset_data(..., true)` matrix.
  The Y flip compensates for Metal's viewport convention. Use a full-surface
  Metal viewport and the core's viewport-clipped scissor intersected with
  the actual surface. Do not apply the viewport transform twice.
- The 128-entry render pipeline map keys on both function IDs, packed input
  mask, color/depth formats, write mask, blend, depth, cull and winding. It
  caches failures too; a full map evicts its first ordered key. Depth state
  has at most 16 compare/write combinations. Stencil is never modified.
- `end_draw()` rechecks the cache after taking a submission permit and
  applying invalidations, then checks the guest color tag. Load/store existing
  attachments, including packed stencil. Issue one `drawPrimitives` or
  `drawIndexedPrimitives`. Only a committed draw loses uniform-clear metadata
  for written channels and writable depth. This also prevents a stale opaque
  alpha fast path. A later mask that cannot preserve nonuniform contents
  still follows the Stage 3 discard rule.
- Rejected draws and late failures use the core's no-op path so clause
  dependencies and cleanup still run. No draw command buffer is committed
  on failure. Warnings are throttled to one per five seconds. Snapshots,
  compilation and a command buffer per draw can stall the guest.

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
- Guest clears, draws and flips share one queue and three per-slot permits. Each
  submission waits for its own slot before reuse or resize. Early exits
  release locally; only completion releases a committed slot. Command errors
  flag cache invalidation on the next submission. Only the CPU snapshot is
  shared synchronously between geometry, texture uploads and flips. Normal command
  buffers retain per-draw GPU resources until completion.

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
presenter compiles its MSL 2.4 conversion kernel at initialization and guest
functions on demand. No bundled library or newer deployment target is required.

## Device validation and remaining work

Run `python3 ios/tests/test_metal_renderer.py -v` on a C++20 host. This exercises
selection, layout, clipping, byte order, scaling, surface keys, guest tags,
eviction, clear masks, golden MSL, opcode and malformed-input rejection,
constant packing, attribute conversion, index expansion, register gating,
texture decoding, rectangular swizzles, sampler keys, source changes, sparse
bindings, mock compile failures and pipeline keys, not the Apple SDK, VM or GPU.

On Apple, enable Metal API Validation, GPU capture and RSX trace. Use the
`test_color_triangle` pair in the host driver: MOV input 0 to position, MOV
input 3 to front diffuse, MOV COL0 to R0 with 32-bit exports. Enable inputs
0 and 3, front diffuse output and all color writes. **Disable dithering**
(the RSX reset state enables it), depth/stencil, culling and blending. Clear
a local 64×64 A8R8G8B8 surface, pitch 256, to opaque black. Set a full
viewport/scissor, scale `(32,-32,0.5)` and offset `(32,32,0.5)`. Supply three
local float4 positions `(-.75,-.75,0,1)`, `(.75,-.75,0,1)`, `(0,.75,0,1)`
with opaque red, green and blue UNORM8 attributes. Draw TRIANGLES and flip
the matching display buffer. Look for `compiled guest function` and
`submitted guest draw`, a load/store pass with one triangle, preserved
background and blue at the top. Repeat with U16 and U32 indices, nonzero
first/base, strip, fan, quads, scissor, opposite winding, alpha blend and
overlapping triangles against cleared Z16 and Z24S8. Check stencil survives.

For a textured triangle, use the VP from `test_pair` (inputs 0 and 8,
TEX0 enabled) with UVs `(0,1)`, `(1,1)`, `(.5,0)` and a single `TEX R0,
TEX0, texture[5]` ending the FP. On unit 5 use a separate aligned local
offset, `FORMAT=0x0001A529`, `IMAGE_RECT=0x00020002`, `CONTROL0=0x80060000`,
`CONTROL1=0xAAE4`, `CONTROL3=12`, `ADDRESS=0x00030303`, `FILTER=0x01010000`.
Write opaque red/green then blue/white in ARGB byte order, padding the first
row by four bytes. Check the four regions and both bindings at slot 5 in a
capture. Change a texel between draws, then change just filtering or wrap:
expect a new image then a reused image with a different sampler, same PSO.
Repeat with a rectangular Morton pattern, BC1/2/3 alpha fixtures, TXP with
nonunit W, two units and a DMA overwrite. Disable one referenced unit, bind
the color target as input, request a mip chain or cross local memory's end:
expect no geometry and recovery on the next valid draw. Rotate more than 32
images with all slots busy and inspect memory and command-buffer errors.

Change just constants (same IDs, new pixels), then code or pipeline state
(different pipeline). Try KIL, missing END, mismatched varying,
truncated array, restart, a second range, unsupported target and missing
clear. Expect throttled skips, **no geometry pass** for rejected cases and
no stale draw on recovery. Stress more than 64 functions and 128 pipelines.

Enable Metal API Validation on device. Select Metal, restart, and verify
`Guest clears, limited textured draws and scanout ready`. Use a guest CPU-written pattern with distinct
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
| Textures | Validate uploads and samplers on device, then expand formats, mip chains, remaps and memory coverage | 2–4 weeks |
| Surfaces | Track color/depth aliases and cache invalidation; pass guest clear, blit and readback tests | 3–6 weeks |
| Shaders | Validate compiled subset and bindings; expand precision, control flow, texture and export support | 4–8 weeks |
| Geometry and pipeline cache | Validate first draws, then expand fetch modes, fixed-function coverage, batching and cache policy | 3–6 weeks |
| Compatibility | Validate synchronization, queries, MSAA and memory pressure against captures; enable each flag only after tests | 6–12+ weeks |
