# ARMSX3: native Metal bring-up (iOS 15.5)

**Expected result: guest clears, limited textured triangles, color transfers, scanout and basic native overlays.**
Metal can draw into a matching, previously cleared color target and display
it, write back supported color surfaces, or display a CPU-written image. Unsupported
draws are skipped, not handed to Vulkan. Unsupported shaders, textures and
memory accesses can still leave frames blank, stale or incomplete. No screenshot
readback or calls into Vulkan/MoltenVK.

## Stage 11 status

Wired in source; an Apple build and device validation are still required.
Vulkan remains the iOS default. Choose **Settings → Renderer → Renderer →
Metal (experimental, limited draws and blits)** and start a new session. The global and
per-game settings files store `Video` → `Renderer: Metal`, not the display
label. The product override no longer pins Vulkan on Metal builds, and the
title database cannot select a renderer. On iOS, old Null or OpenGL settings
fall back to Vulkan. Switch back to Vulkan for gameplay.

Stage 11 adds 8-bit export alpha tests, one- and two-sided Z24S8 stencil,
VP address loads, indexed constants and selected vector predicates, and
bounded FP repetitions with breaks. Dithering **still blocks draws**, including
the RSX reset default. These are host-tested paths, not game compatibility claims.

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

### Supported memory and sample matrix

| Resource | Local | Mapped main memory |
| --- | --- | --- |
| VP constants / FP code, vertex and index fetch | Transform store / local FP and geometry | No |
| FP sampled images | 2D, cube, 3D | Same formats, dimensions, filters and mip layouts; contiguous, untiled mapping only |
| Linear color | 1×, 2×, 4×; clear, draw, read flush | 1× only; clear, draw, read flush with a complete baseline |
| Linear Z16 / Z24S8 | 1×, 2×, 4×; clear and depth test, Z24S8 stencil test/write, no download | No |
| NV3089 | Single-sample or expanded MSAA source to single-sample guest bytes | No |
| Display buffer | Single-sample or exact expanded color layout | No |
| Native overlays | On the drawable only, after guest scanout | No guest-memory reads or writes |

### Mapped main memory

`RSXTexture.cpp` encodes location + 1 in the low two FORMAT bits. The graph
engine resolves framebuffer base addresses, so also retain the original
host DMA offset from `surface_offset` for a main color key. Never add a local
base to an IO address. Require the translation to agree with the layout EA;
shifted window origins without that agreement are unsupported. Geometry,
FP code, scanout descriptors and blit DMA remain local only.

`Utils/rsx_utils.cpp` checks for mapped IO pages, **not** contiguous EAs.
`MTLMemory.h` checks the whole nonempty span through the last visible byte
against `ctx.fw.main_mem_size`, caps it at 32 MiB including padding and
rejects any overlap with a bound main tile, including a tile starting inside
the span. Using `NV47/FW/RSXIOMap.hpp` and `sys_rsx_context_iomap` as the
layout reference, require **each** 1 MiB IO page to resolve to the expected
consecutive page below local memory, with a matching reverse entry. Reject
zero EA, holes, wrap, discontiguous pages and ambiguous mappings. Main
surfaces are not swizzled; packed/Morton *textures* are distinct from tiles.

Keep IO and EA in cache keys. Overlap eviction, DMA and queued invalidations
operate on EAs in both domains. A main blit destination drops the main image
caches conservatively. Use a nonblocking shared `sys_rsx_mtx` guard, the
core's configured `reservation_lock` (stride one; exclusive for writeback)
and `vm::try_access`, not guest pointers. Revalidate mappings after taking
the reservation and after copying; recheck them at submission as well.
Never hold a reservation across a GPU wait. Main color initialization must
save all visible rows. On a read flush, revalidate even a no-longer-bound
target using its own IO offset, compare the full baseline, check writability
and write visible rows only. This does not implement fault tracking, atomic
multi-row writes or detection of all concurrent changes or map-away-and-back
sequences. A failed check skips the operation; there is no scatter/gather.

## Guest surfaces and clears

`core_renderer::clear` decodes RSX state and binds the framebuffer independently
of the draw gate. `on_framebuffer_bound` uses the resolved addresses, actual
pitches, target slots and clip dimensions in `rsx::framebuffer_layout`. It
records `gcm_framebuffer_info` for supported attachments. Skip overlapping active
attachments, swizzles, float depth and unlisted formats. Addresses and pitches
must be texel-aligned and the last visible sample must fit in guest memory.

| RSX surface | Private Metal texture | Clear interpretation |
| --- | --- | --- |
| A8R8G8B8, X8R8G8B8 (Z/O) | BGRA8Unorm | Normalized RGBA; X fixed to 0/1 |
| A8B8G8R8, X8B8G8R8 (Z/O) | RGBA8Unorm | Core already swapped R/B values and mask; X fixed to 0/1 |
| Z16 unsigned | Depth32Float | Core-normalized depth, no stencil |
| Z24S8 unsigned | Depth32Float_Stencil8 | Core-normalized depth and 8-bit stencil |

- `MTLSurface.h` keys by guest address, IO offset where applicable, exact RSX
  format and AA mode, width, height and pitch. A bind drops incompatible overlaps even if `ignore_change` is set.
  Unrelated buffers survive rotation between display addresses. Textures are
  allocated on the first supported clear. The least-recently-used cache holds
  at most 32 entries and 64 MiB, charging the larger of nominal and allocated
  bytes plus any saved guest color bytes. A clear also limits its destination
  set to 64 MiB. Temporary scissor textures, staging buffers, uploads and
  resources retained by in-flight commands are additional.
- Full clears use a render pass with clear/store actions, no draw. Preserve a
  defined, unselected depth/stencil aspect with load/store. Track which
  channels are defined and which have a uniform value. Masked color clears
  can reuse uniform unselected channels; a first full RGB clear leaves A
  undefined if not selected. A partial stencil write mask requires known
  uniform stencil bits. Undefined alpha is never used as display opacity.
- RSX applies the viewport to draws, **not** clears. Intersect the decoded
  scissor with the surface. A load action cannot be restricted by setting an
  encoder scissor, so at 1× clear a region-sized texture and blit just that rectangle
  into an initialized target. The copy moves both aspects of packed depth/stencil.
  If preserving masked channels, stencil bits or pixels outside the rectangle
  needs unavailable contents, discard the affected entry rather than widening
  the clear. Empty regions and disabled masks do nothing.
- Context switches drop the bindings and cache. DMA write barriers and blit
  destinations invalidate overlaps. Swizzled local blits drop both image
  caches. Three guest pixel samples (first, middle, last) detect some direct
  CPU writes before color reuse. Transfers require a stronger check below.
- The scanout compute pipeline is independent of guest shaders.

### Local multisampling and color resolve

| RSX `surface_antialiasing` | Private attachment | Guest dimensions |
| --- | --- | --- |
| Center 1 | `2D`, sample count 1 | W × H |
| Diagonal centered 2 | `2DMultisample`, sample count 2 | 2W × H |
| Square centered 4 or square rotated 4 | `2DMultisample`, sample count 4 | 2W × 2H |

Use the factors from `Core/RSXGraphEngine.cpp` and sample counts from
`Common/TextureUtils.cpp`. Keep logical dimensions for rasterization; require
the expanded width and height ≤4096, pitch ≥ expanded row bytes and ≤16 KiB.
Use `pitch * (expanded_height - 1) + expanded_row_bytes` for the entire
footprint, including the last sample row. Charge all samples against the
surface cache. Require the device's `supportsTextureSampleCount`, a compiled
resolve kernel and ≤32 MiB nominal MSAA color data. Color and depth must
agree on AA mode, and `rasterSampleCount` is part of the PSO key. Require
enabled raster MSAA exactly for multisampled draws, with the full sample
mask and no alpha-to-coverage/one. Use Metal's standard sample positions;
no claim of exact RSX sample locations for either 4× pattern.

Full clears and draw load/store passes preserve the private samples for later
draws. Reject scissored MSAA clears rather than blitting incompatible textures
or widening the clear. For scanout, read flush or blit of the **expanded**
color layout, `expand_samples` reads `texture2d_ms` into a temporary matching
single-sample color texture on the same command buffer. Like the repo's
`Program/MSAA/ColorResolvePassGfx.glsl`, use X-fastest sample order (0/1,
then 2/3 on the second row at 4×). This is **not** a hardware average.
Tags, original guest bytes, transfer limits and display matching use the
expanded layout too. An overlapping but incompatible display descriptor
does not reinterpret the samples. No MSAA import, averaging, unresolve,
sampling from cached attachments, depth/stencil resolve or per-sample shader.

## Color writeback and guest blits

`rsx::thread::flush_guest_data` in `RSXThread.cpp` requests a synchronous
read via `on_invalidate_memory_range`.
Only an ordinary `read` on the RSX thread for the bound context flushes
fully contained, cached color targets before invalidating the range. Treat
the incoming end as inclusive, including `0xffffffff` for a global flush.
Off-thread notifications, writes and unmaps only queue invalidation. In
particular `NV47/HW/nv0039.cpp` issues `write_barrier` **after** DMA; writing
back there would overwrite the DMA result. The core's `read_barrier` handles
ZCULL, not color downloads. There is no access-violation handler, page
protection or continuous `Write Color Buffers` emulation. No automatic
writeback at flip, eviction or context switch.

- `MTLTransfer.h` requires linear color (expanded first for local MSAA), complete RGBA
  definition, and at most 32 MiB per image at a 256-byte-aligned staging
  pitch. A full initializing clear saves the visible guest bytes if they fit
  the surface budget. A full replacement refreshes them; partial clears and
  draws preserve the baseline. Allocation or snapshot failure disables the
  transfer, not local scanout. Missing baselines reject main surfaces outright.
  RGB-only initial contents cannot supply alpha.
- Drain the three submission permits and process invalidations **before**
  using the cache. A synchronous blit on the same queue copies the private
  texture into a shared buffer. Wait for completed status before accessing
  the pixels. Reverse the four physical bytes: BGRA → ARGB, RGBA → ABGR;
  preserve A and force X to the surface's Z/O value. Never use the scanout
  path that forces opaque alpha. Compare every visible source byte with the
  saved baseline, check the destination mapping and use `vm::try_access`
  for visible rows only. Padding is not written. This is not atomic against
  racing CPU writes or unmaps; a late failure can leave a prefix of rows.
- `NV47/HW/nv3089.cpp` calls `scaled_image_from_memory` for decoded SRCCOPY
  unless CPU processing is forced. Accept both DMA handles set to local
  framebuffer, 4-byte A8R8G8B8 to A8R8G8B8, exact expanded source key and no
  overlap. The destination must be uncached or exactly replace a cached
  A8R8G8B8 surface. Local tiling is transparent; main-memory reservation
  locks are not entered. Validate base plus decoded offsets in 64 bits;
  never use the guest pointers. Accept positive scales that reproduce the
  reported dimensions exactly. Apply the clip origin in **scaled source**
  space, not to the destination. Both decoded origins already include the
  engine's integer input-offset adjustment.
- For 1:1 copies or nearest scaling, pack from the GPU readback on the CPU
  at pixel centers. Return true only after all destination writes succeed.
  A filtered scale instead writes back the matching **source**, invalidates
  it and returns false for the core's interpolation. Invalidate destination
  surfaces and texture uploads on either path. The result is guest memory,
  not a new Metal render attachment; further draws require a fresh clear.
  This is synchronous and can stall. Other cases (including RGB565, main
  memory, swizzled output, mirrors, incompatible aliases, missing or stale
  surfaces) return false without claiming the copy. Core fallback or forced
  CPU blits can still read stale memory when no readback was possible.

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
VP stays straight-line with masked predicates. FP accepts bounded conditional
regions and loops. Counts use named
opcode slots in `RSXVertexProgram.h` and `Assembler/FPOpcodes.h`, including
NOP, excluding holes and the two emulator-only OR16 opcodes. They measure
neither instruction variants nor game compatibility.

| Engine | Accepted | Named slots |
| --- | --- | --- |
| VP vector | NOP, MOV, MUL, ADD, MAD, DP3, DPH, DP4, DST, MIN, MAX, FRC, FLR, SLT, SGE, SLE, SGT, SEQ, SNE, STR, SFL, SSG, ARL | 23/24 (95.83%) |
| VP scalar | NOP, MOV, RCP, RSQ, EX2, LG2, SIN, COS | 8/21 (38.10%) |
| FP | NOP, MOV, MUL, ADD, MAD, DP2, DP2A, DP3, DP4, DST, MIN, MAX, FRC, FLR, SLT, SGE, SLE, SGT, SEQ, SNE, STR, SFL, LRP, DIV, RCP, RSQ, EX2, LG2, SIN, COS, PK2, UP2, DDX, DDY, TEX, TXP, TXD, TXL, TXB, IFE, KIL, LOOP, REP, BRK | 44/67 (65.67%) |

- `rsx_vertex`: float4 `[[attribute(n)]]` for each used input 0–15. VP R0–31,
  direct constants 0–467, vector masks, swizzle, abs/negate, saturation and
  simultaneous vector temp/result writes. ADD uses sources 0 and **2**, FP ADD 0 and 1.
  Require all four position lanes in o0. Apply the RSX scale/offset matrix
  once to the final homogeneous position, after masked output writes.
- As in `VertexProgramDecompiler.cpp` and `GLSLInterpreter/VertexInterpreter.glsl`,
  DPH dots `(src0.xyz, 1)` with src1. Scalar instructions consume swizzled
  source 2 X, splat the result, and use the scalar mask, temp and inverse
  result selector. Use the decompiler's positive floor of 1e-10 for scalar
  RSQ and LG2. No scalar double write, dual issue or VP branches.
- ARL writes A0/A1 from modified source 0. Use truncation toward zero as in
  both executable `ivec4` conversions, not floor for negative fractions.
  Require the selected lane on the latest ARL to that register: the decompiler
  masks the write but the interpreter replaces the vector. No result write,
  saturation or predicated ARL. For `index_const`, upload exactly c0–467 in
  order (7,488 bytes), **including** direct constants at their real indices.
  As in `RSXVertexPrologue.glsl`, wrap the base plus selected address at 512,
  return zero for 468–511 and never read the extra transform-store rows. Guard
  the signed conversion before indexing. Keep rejecting out-of-range direct
  constants, missing address lanes and `index_input`; neither reference gives
  an indexed temp fetch. Direct-only programs still use compact uploads.
- Accept unconditional vector CC0/CC1-only updates with an update flag, no
  result and no temp. An enabled nontrivial LT/EQ/GT predicate selects per
  lane against the swizzled CC and preserves an already-written temp or
  result. Reject undefined lanes, never-execute ALU, conditional scalar or
  double writes, predicated CC updates and mixed CC/data destinations.
- Enabled o1/o2 → COL0/1, o7–o15 → TEX0–8. The `varyings` mask and `[[user(vN)]]`
  use FP attribute numbers 1, 2 and 4–12. Partial varyings start at (0,0,0,1).
  FP clamps color inputs. A 2D coordinate override is accepted only when the
  instruction reads neither Z nor W after swizzling.
- `rsx_fragment`: one full RGBA export from R0 (32-bit exports) or H0 to
  `[[color(0)]]`. R and H temporaries 0–47 can mix. Compute in float and
  round H writes through `half4`. Follow `Assembler/FPOpcodes.cpp`'s register
  file ranges: H2n and H2n+1 overlap Rn. Writes invalidate overlapping lanes
  of the other width. Reject reads needing alias reconstruction, undefined
  lanes, indirect addressing, depth exports, extra scaling or unsupported
  precision. PK2 bitcasts the rounded XY pair into one replicated float;
  UP2 reinterprets full-width X as two halves and repeats XYXY. Reject half
  or saturated pack destinations and modified or half-temp unpack sources.
  No bit-exact rounding, NaN or denormal guarantees.
- `FragmentProgramDecompiler.cpp` and `GLSLCommon.cpp` define scalar X
  replication, RSQ of absolute X, DP2A's third operand X, DIV's divisor X,
  LRP as `mix(src2,src1,src0)`, DST's YZ/YW dependencies, and comparisons
  returning 0 or 1. DDX/DDY map to `dfdx`/`dfdy` after swizzle and modifiers.
  Check lanes independently of destination width for dot, pack and scalar ops.
- Unconditional result or condition-only writes can set masked CC0/CC1.
  Test the selected, swizzled CC against zero with LT/EQ/GT bits. Predicated
  data writes use per-lane `select` and require initialized preserved lanes;
  skip never-execute ALU and predicated CC updates. Flow uses `any`, not a
  test of source color. Accept no-destination KIL and IFE; KIL accumulates
  the predicate and discards before export, leaving derivative evaluation
  intact. Accept `RSX_SHADER_CONTROL_USES_KIL` without using it to infer an op.
- As in `Assembler/FPToCFG.cpp`, IFE else and end offsets are absolute
  **word** offsets including literals. Accept up to eight nested, noncrossing
  forward regions, nonempty then arms and optional else (`else == end` if
  absent). Targets must be instruction boundaries at or before the END
  instruction. Declare temporaries in function scope but intersect defined
  lanes at each join, including the bypass path. Reject DDX/DDY and implicit
  gradient TEX/TXP/TXB inside branches. Explicit TXD/TXL remain eligible.
- LOOP/REP use the same absolute word end targets and shared eight-region
  depth limit. `FragmentProgramDecompiler.cpp` and `FragmentInterpreter.glsl`
  test the entry predicate once and iterate `SRC1.rep_count` times. Enforce
  **64 total encoded iterations** per program, no nested loops. The initial
  counter and signed increment cannot affect these bodies: index-register
  access stays rejected. Zero trips bypass the body. BRK tests `any` within
  a loop, including inside IFE. Intersect defined lanes across exits, breaks
  and possible bypasses; reject loss of entry lanes on a repeated back edge
  (including R/H aliases). No implicit gradients inside loops. Reject empty,
  crossing, unaligned, literal or past-END targets, stray breaks, jumps,
  calls and RET. Never truncate a loop to fit the budget.
- Both stages reserve `[[buffer(0)]]` when constants are used. Pack float4s
  in `constant_offsets` order, byte offsets into the transform constant file
  or the original FP snapshot (same halfword swap for FP data). Each draw
  uploads the current values, including when both functions and the render
  pipeline were cached. `texture_samplers` is a direct
  mask: unit N uses both `[[texture(N)]]` and `[[sampler(N)]]`, N=0–15.
  Each referenced unit has its own MSL texture type. Use source 0 XY for
  normalized 2D coordinates, XYZ for cube directions or normalized 3D
  coordinates. Like `Program/GLSLCommon.cpp` and `RSXFragmentTextureOps.glsl`,
  TEX samples directly and TXP divides those lanes by W, both with implicit
  derivatives. TXL and TXB use **source 1 X** for explicit `level()` or
  derivative `bias()` respectively. TXD uses sources 1 and 2 as the X and Y
  derivatives, with the same lanes as the coordinates: `gradient2d` (XY),
  `gradientcube` or `gradient3d` (XYZ). Check every required source lane
  after swizzling, including both gradients and TXP's W, even for a partial
  result mask. Apply source modifiers before projection or sampling.
  Remap the sampled RGBA before saturation, half conversion and masked writes.
  Bump, expand and vertex sampling remain unsupported.
- On a miss `newLibraryWithSource` compiles MSL 2.4 synchronously on the RSX
  thread; `newFunctionWithName` must also succeed. A 64-entry per-device LRU
  retains libraries, functions and layouts or negative results until eviction
  or shutdown. Match the stage, instruction hash and state **and** compare
  the canonical words/state; literal values and trailing bytes are not code.
  Each new entry receives a renderer-local serial; a hash collision or an
  evicted and recompiled function cannot select another pair's pipeline.

## Fragment textures and samplers

`MTLTexture.h` validates the raw NV4097 state without throwing on bad enums.
Only FP-referenced units need to be enabled and supported. Require local or
validated main memory, normalized mode, no stored border (`BORDER_COLOR` bit set), a nonzero declared
level count, zero FILTER and anisotropy biases, no signed conversion, gamma,
expansion or alpha kill. Reject render-target feedback and any
overlap with a cached GPU surface. No sampling from a placeholder image or
a previous draw's bindings. These formats are **sampled images**, not new
render-target, transfer or display formats.

| FORMAT low byte (local / main) | Guest image | Metal binding | Limits |
| --- | --- | --- | --- |
| `0x29` / `0x2A` | 2D | `texture2d<float>` | All 15 formats below. 1–4096 per axis. |
| `0x2D` / `0x2E` | 2D + cube bit | `texturecube<float>` | All 15 formats. Six square faces, 1–4096 per side, 128-byte-aligned base. |
| `0x39` / `0x3A` | 3D | `texture3d<float>` | The 10 single-texel formats below. 1–2048 per axis. Pitched NPOT allowed; packed requires power-of-two X, Y and Z. |

`RSXTexture.cpp` takes pitch from CONTROL3 bits 0–19 and depth from bits
20–31 **only for 3D**. Depth one still needs a 3D binding. Reject zero
depth, mixed cube/3D, 1D and all other low bytes. No 3D DXT: the core's
volume path in `Common/TextureUtils.cpp` distinguishes Nvidia VTC from
planar blocks. Do not assume a slice layout for these or 2×1 volume blocks.

| Guest format | Guest block | Packed (`SZ`) | CPU conversion to BGRA8Unorm, before CONTROL1 |
| --- | --- | --- | --- |
| B8 | 1 byte | Morton | `B B B FF` (L8-like) |
| G8B8 | 2 bytes | Morton | Guest `G B` → `B G B G`; not automatically A8L8 |
| R5G6B5, R6G5B5 | 2 bytes | Morton | RGB in the named bit widths, opaque alpha |
| A1R5G5B5, D1R5G5B5, R5G5B5A1 | 2 bytes | Morton | High or low alpha bit → 0/255; ignore D and use 255 |
| A4R4G4B4 | 2 bytes | Morton | Expand each nibble to 8 bits, including A |
| A8R8G8B8, D8R8G8B8 | 4 bytes | Morton | `A R G B` → `B G R A`; ignore D and use 255 |
| COMPRESSED_B8R8_G8R8, COMPRESSED_R8B8_R8G8 | 4 bytes per 2×1 | Tight block rows | `B R0 G R1` or `R0 B R1 G` → two opaque pixels sharing B/G |
| DXT1 | 8 bytes per 4×4 | Tight block rows | BC1 including transparent selectors |
| DXT23 (DXT3) | 16 bytes per 4×4 | Tight block rows | BC2 explicit 4-bit alpha |
| DXT45 (DXT5) | 16 bytes per 4×4 | Tight block rows | BC3 interpolated alpha |

- Linear (`LN`) images use pitched rows of the listed blocks. Handle 16-bit
  words as big-endian and round each UNORM component to the nearest byte.
  Use the base channel mapping in `VK/VKFormats.cpp` and the byte order in
  `Common/TextureUtils.cpp`. In particular, the two shared-channel formats
  are **not** a YUV-to-RGB conversion. Require a complete pair even at an odd
  right edge; discard only its invisible second pixel.
- Morton is X-bit first as in `Utils/image_utils.hpp`. For 2D and cube faces accept complete runs
  of square tiles: the shorter axis must be a power of two and divide the
  longer one. The low bits interleave inside the square; remaining long-axis
  bits select consecutive squares. This includes all power-of-two rectangles
  and some NPOT images (e.g. 12×4 and 4×12). Each halved level still tiles
  exactly, reaching a single row or column. Reject other shapes rather than
  assuming holes or padding beyond the tight span in `Common/TextureUtils.cpp`.
- For packed volumes, interleave X, Y, Z from the low bits upward, skipping
  exhausted axes, as in `calculate_z_index`. Build a mask per axis per mip
  and increment just those bits during decode. Untile the whole level, not
  independent XY planes. Pitched volumes instead advance by pitch × height
  per Z plane. Decode into consecutive tightly packed BGRA planes.
- Like `Common/TextureUtils.cpp`, 2D and cube DXT do **not** interleave block
  addresses or byte-swap endpoints. Round up to whole 4×4 blocks, decode
  with the repo's `3rdparty/bcdec/bcdec.hpp` and clip edge blocks. Packed
  layouts ignore the pitch register. No native BC requirement: the app's
  `ThemeSceneRenderer.supportsBC` checks `supportsBCTextureCompression` only
  from iOS 16.4. Use CPU decode on every device for the iOS 15.5 path.
- Clamp the declared count as in `fragment_texture::get_exact_mipmap_count`:
  up to XY = 1×1 for non-DXT formats (at most 13 levels, even if Z would
  allow more), or until the smaller DXT axis has one block.
  Retain single-level edge blocks; require power-of-two axes for multi-level
  DXT. Halve each texel axis independently, rounding down to at least one.
  Linear levels retain the register pitch, packed levels recompute tight
  pitches. Each next level begins after **all** rows of all depth planes of
  the previous level including final-row padding, with no inter-level
  alignment. Decode each Morton level independently.
- Use the face-major order from `Common/TextureUtils.cpp`'s subresource
  walker, not a flat size estimate. Each face contains its entire mip chain.
  Linear faces follow the last full pitched row. Only packed faces round
  the next face offset up to 128 bytes (`gcm_enums.h`). No final row or
  alignment padding is required after the last visible block of the last
  face. Preserve guest face order as Metal slices 0–5; no CPU flips or
  seam emulation. Verify face orientation and filtering on device.
- Require block-aligned address and pitch, pitch
  from one full row through 16 KiB. Bound the guest span through the last
  visible block in 64 bits, including intervening padding. Each draw has
  separate 32 MiB source and decoded budgets summed over referenced slots.
  `vm::try_access` snapshots the entire span even on a cache hit. Exact byte
  comparison catches direct guest changes between snapshots; no protection
  against writes racing a copy or made after it without notification.
- A separate 32-entry, 64 MiB LRU keys by EA, IO offset if main, base format, dimension,
  width, height, depth, effective pitch, layout and effective level count.
  Charge the saved source plus the larger of nominal and allocated texture
  bytes. On a miss, `replaceRegion` fills each face and mip of a new shared
  shader-read texture. A 3D mip uses slice zero and a region spanning that
  mip's depth, with width × 4 bytes per row and width × height × 4 between
  planes. No generated mipmaps or mutation of a texture
  referenced by an in-flight draw. The reusable guest snapshot, temporary
  decode and resources retained by commands are outside the LRU budget.
  Overlapping replacements and framebuffer binds evict entries. Use the
  surface invalidation hooks for notifications, DMA, blits, context changes
  and command errors. This cannot recover GPU-only contents after eviction.
- For these formats `RSXTexture.cpp` uses the ordinary ARGB encoding in
  `Utils/color_utils.hpp`. CONTROL1 bits 0–7 select source A/R/G/B in two-bit
  fields, low to high for output A/R/G/B. Bits 8–15 select zero, one or the
  selected channel (0/1/2). Reject mode 3 or any high word. `0xAAE4` is
  identity, `0xAA6C` exchanges R/B and `0xAAFE` makes G8B8 read as RGB=B,
  A=G. Convert to RGBA indices into `[R,G,B,A,0,1]`. For textured draws only,
  `setFragmentBytes` supplies 16 `uchar4` entries at **fragment** buffer 1,
  indexed by the original unit. The MSL helper remaps the filtered sample.
  Two units can use different remaps of one upload without new shader keys,
  image views, duplicated textures or changes to in-flight draws.
- Cache up to 128 sampler states by S/T/R wrap, independent min/mag filters,
  mip filter, effective LOD clamps and maximum anisotropy. CONTROL0 bits 4–6
  select 1/2/4/6/8/10/12/16× for `MTLSamplerDescriptor.maxAnisotropy`.
  Follow `fragment_texture::max_aniso()` for valid configuration overrides
  outside strict mode. Map wrap → repeat, mirror → mirror repeat, clamp and
  clamp-to-edge → clamp-to-edge as in Vulkan. Reject border and mirror-once
  modes. Validate R (ADDRESS bits 16–19) for cubes and volumes and set
  `rAddressMode`; canonicalize unused R to clamp-to-edge for 2D. Cube face
  selection uses native direction sampling, not three independently wrapped
  coordinates. Minifiers 1–2 use level zero; 3–4 choose the nearest mip and 5–6
  interpolate mips. Odd minifiers use nearest texels, even ones linear.
  A single-level image keeps only the within-level filter. Decode unsigned
  4.8 min/max LOD from CONTROL0 bits 19–30 and 7–18, reject inverted ranges,
  and cap each at the last level. No convolution, sampler bias or generation.
- The canonical FP key and hash include only **referenced** texture types.
  Changing 2D/cube/3D at a used unit changes the function and thus PSO;
  dimensions in texels, addresses, remaps and sampler values are not shader state.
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
| Targets | Linear A8R8G8B8 or A8B8G8R8 in slot A, sample/memory matrix above. Exact cached texture, RGB and all written channels already defined. Require a matching clear for each tested depth/stencil aspect. No implicit clear/import or draws without color. |
| Raster | Smooth filled faces, cull off/front/back, CW or CCW. Normal depth clip `[0,1]`, finite transform, zero surface and window origins, covering window clip of type zero, nonempty resolved scissor. No depth clamp, ignore-W, bounds, fill offset, polygon smoothing/stipple, point sprites, user planes or two-sided lighting. |
| Output | Nonempty RGBA write mask. Blend off or ADD for both RGB and alpha with separate factors from zero, one, source alpha and its inverse. Reject logic ops, dithering, sRGB, alpha-to-coverage/one and partial sample masks. |
| Alpha | Off or NEVER, LESS, EQUAL, LEQUAL, GREATER, NOTEQUAL, GEQUAL, ALWAYS on the exported alpha against the 8-bit reference. Independent of the color write mask. |
| Depth | All eight compares, writes on/off on Z16 or Z24S8. With depth off, allow no attachment or stencil-only use of Z24S8 (depth ALWAYS, writes off). |
| Stencil | Off or initialized Z24S8 stencil. All eight compares, separate 8-bit reference, read and write masks per face. Fail, depth-fail and pass each support KEEP, ZERO, REPLACE, saturating INCR/DECR, INVERT and wrapping INCR/DECR. |

- `rsx_decode.h` selects the low byte of each mask/reference. Validate the
  enables and active enums before conversion. Follow `VK/VKGSRender.cpp`
  and `VK/VKDraw.cpp`: one-sided stencil copies the front face to **both**
  descriptors; two-sided uses the back registers independently. Set both
  references on each encoder, including cache hits. Preserve the existing
  front winding. Undefined untested packed aspects need no load.
- `VKFragmentProgram.cpp`, `GLSLCommon.cpp`, `RSXFragmentPrologue.glsl` and
  `RSXROPEpilogue.glsl` define the export order. After all guest operations
  and deferred KIL, clear the low 12 float mantissa bits, apply
  `max(floor(fma(value, 255, 0.5)), 0)` and test before blending. With Alpha
  Test on, Shader Precision Low rounds just the tested alpha; otherwise round
  the full export, normalizing R0 in float or H0 through native half. Compare
  float results in integral units (the common `/255` cancels); compare the
  rounded half result against the normalized float reference. Do not clamp
  values above one before the test. No forced early fragment tests.
- `RSXCoreRenderer.cpp` decodes dither, but the Vulkan draw and ROP paths
  provide no dither operation or explicit 8-bit exemption. Output rounding
  is controlled by precision, not dither. This is not evidence for a no-op.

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
  mask, color/depth formats, sample count, write mask, blend, tests, cull and
  winding. It caches failures too. Both it and the 128-entry depth/stencil
  map include depth enable/compare/write, stencil enables and both full faces
  (including references), and alpha enable/function/reference/rounding. Each
  full map evicts its first ordered key. Alpha also keys the FP function;
  reject a mismatch before preparing a PSO.
- `end_draw()` rechecks the cache after taking a submission permit and
  applying invalidations, then checks the guest color tag. Load/store existing
  attachments, including packed stencil. Issue one `drawPrimitives` or
  `drawIndexedPrimitives`. Only a committed draw loses uniform-clear metadata
  for written channels, writable depth and stencil where either face has a
  nonzero write mask and a non-KEEP op. Alpha NEVER preserves all three.
  This also prevents a stale opaque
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
  flag cache invalidation on the next submission. The reusable CPU snapshot is
  shared synchronously between geometry, texture uploads, transfers and flips. Normal command
  buffers retain per-draw GPU resources until completion.

## Native overlay pass

On `HAVE_METAL` builds only, an explicit Metal session with **Use native
user interface** enabled creates the core display manager in `RSXThread.cpp`.
The GL/Vulkan branch is unchanged. No separate UI input implementation,
boot audio, UIKit access, extra drawable or second presentation. The pass
does not modify guest targets or writeback. `MTLOverlay.mm` loads the BGRA
drawable after the clear and optional blit, before `presentDrawable`, on
the flip's command buffer. It opens no encoder without a supported batch.

- Use the manager lock through the compiled-list/update sequence, update
  once per view, and dispose retired UIDs outside the lock as in `VKPresent.cpp`.
  Use window space if requested or if scanout failed; otherwise respect the
  fitted guest rectangle. Scale virtual top-left positions, optionally snap
  to pixel edges, invert Y into Metal clip space, and intersect the optional
  virtual clip rectangle with the viewport at pixel centers.
- Follow `VKOverlays.cpp` and `Program/GLSLSnippets/OverlayRender*.glsl`:
  triangle strips or independent strip-ordered quads (012, 213), straight
  source-alpha RGB blending preserving drawable alpha, RGBA tint and pulse.
  Solid commands bind no texture. Font batches use linear-filtered R8 array
  pages with layer encoded in V's integer part. Reuse only within the same
  flip with the same font and page count. Raw images require four channels,
  exact RGBA8 size and dimensions ≤2048. Upload immutable shared textures;
  never keep `get_glyph_data()`'s thread-local bytes or raw pointers on the GPU.
- Bound each flip to 256 inspected commands, 65,536 expanded vertices and
  16 MiB of image payload. Skip invalid geometry, missing resources, lines,
  fans, SDF, blur, named icons, backbuffer effects and failed batches. A
  partially supported overlay may omit content; this is not full native UI
  parity. Overlay compilation failure is independent of guest pipelines.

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
presenter compiles its MSL 2.4 conversion and sample expansion kernels and
optional overlay functions at initialization, and guest functions on demand.
No bundled library or newer deployment target is required.

## Device validation and remaining work

Run `python3 ios/tests/test_metal_renderer.py -v` on a C++20 host. This exercises
selection, layout, clipping, byte order, scaling, surface keys, guest tags,
eviction, clear masks, golden MSL, opcode and malformed-input rejection,
constant packing, attribute conversion, index expansion, register gating,
texture decoding, rectangular and volume Morton order, cube face strides,
mip depths and offsets, LOD clamps, all low-word remap encodings, anisotropy,
typed TXD operands, mixed texture types, transfer
regions, readback byte order, guest changes, sampler keys, sparse
bindings, mock compile failures and pipeline keys. Stage 10 adds mixed-width
aliasing, CC masks, branch targets and joins, discard ordering, derivatives,
simulated IO tables and tiles, MSAA footprints, expanded writeback and overlay
geometry/clipping. Stage 11 exercises compare/op conversions with stand-in
Metal enums, register masks, cache separation, aspect validity, alpha export
ordering, VP addressing/predicates, the index helper with scalar stand-ins,
and bounded loop exits and failures. These tests do not run the Apple SDK,
VM or GPU or compile MSL.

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
the color target as input, request zero levels or cross local memory's end:
expect no geometry and recovery on the next valid draw. Rotate more than 32
images with all slots busy and inspect memory and command-buffer errors.

With the same triangle try `FORMAT=0x0001A429`, `CONTROL3=6` and 565 words
`F800 07E0` then `001F FFFF` in big-endian order with two padding bytes per
row. Check the colors and opaque alpha. Change CONTROL1 to `0xAA6C` and
inspect R/B exchange with the same upload and PSO. Sample that address from
two slots with independent remaps. For `FORMAT=0x0001AB29`, `0xAAFE` must
map bytes `40 C0` to RGBA `C0 C0 C0 40`. Capture fragment buffer 1, including
sparse slots. Try each alpha endpoint and an odd-width shared-channel row.
For packed 12×4 RGB565 use `FORMAT=0x00048429`, `IMAGE_RECT=0x000C0004`,
distinct tiles and mip offsets 0, 96, 120 and 126. Repeat transposed.
Reject 5×3 Morton, a short final pair or CONTROL1 `0xABE4` on any referenced
unit; verify no geometry pass, then recovery on the next supported draw.

For mip testing use `FORMAT=0x0003A529`, `IMAGE_RECT=0x00040004`,
`CONTROL3=20`, `FILTER=0x02060000`. Fill 4×4, 2×2 and 1×1 with distinct
colors at guest byte offsets 0, 80 and 120. `CONTROL0=0x88008000` pins
level 1. Restore `0x80060000` and test TXL with source 1 X = 0, 1, 1.5, 2,
then TXB on minified geometry. Inspect the three Metal levels and change
only the last guest texel. Check nearest vs linear mips, a truncated tail,
packed rectangular Morton, and an 8×8 → 4×4 DXT chain. For TXD on the 4×4
pattern, use constant XY and gradients `(.5,0)` and `(0,.5)` to select level 1
at 1× (swizzle XY and ZW of one `(.5,0,0,.5)` literal). With anisotropy
override off, switch CONTROL0 to `0x80060040` and
check the 8× sampler and unchanged upload/PSO on oblique minification.

For a cube use a 128-byte-aligned base, `FORMAT=0x0003852D`,
`IMAGE_RECT=0x00040004` and `ADDRESS=0x00030303`. Give each face a distinct
color and label its corners. Offsets within each face are 0, 64 and 80;
the next face starts every 128 bytes (724 visible-span bytes). Repeat with
`FORMAT=0x0003A52D`, `CONTROL3=20`: offsets 0, 80 and 120, stride 140,
span 824. Disable the TEX0 2D override and supply float4 directions with W=1.
Check ±X, ±Y, ±Z in that order against slices 0–5, tilted directions, seams,
TXL 0/1/2 and TXD with independent direction gradients. Inspect all six
faces of each mip. Change only the last texel on −Z and repeat the draw.

For a 4×4×4 volume use `FORMAT=0x0003A539`, `CONTROL3=0x00400014` and the
same rect. Fill depth 4/2/1 starting at 0/320/400, with 80/40/20 guest bytes
per plane. Inspect a 3D texture, not an array. Repeat with `FORMAT=0x00038539`
and XYZ Morton data at 0/256/288. Use nearest filtering at Z = (slice + .5)/4,
then linear filtering between planes. Compare repeat `ADDRESS=0x00010303`
and clamp `0x00030303` beyond Z=1. Check TXD with gradients `(0,0,.5)` and
`(0,.5,0)` on distinct-color mips at 1×. Switch one slot between 2D, cube
and 3D without changing FP words, then mix them at units 0/5/15. Inspect
typed functions, remaps, samplers and PSO reuse. Try a non-square cube,
missing final face byte, zero depth, packed NPOT volume, VTC, unmapped main memory
or a missing gradient lane. Expect no geometry pass for a referenced failure,
no effect for an unused unit and recovery on the next supported draw.

Blit the cleared/drawn 64×64 target to a different pitched local buffer via
NV3089. Test 1:1 and `DS_DX=DT_DY=0x00080000` (2×) with ZOH, a nonzero
output offset and a cropped clip. Check `guest blit`, preserved alpha and
untouched padding, then sample the result or flip it. For FOH scaling expect
`wrote back blit source` then CPU interpolation, not Metal blit success.
Request a global guest-data flush and inspect `wrote back color surface`,
ARGB and ABGR memory, X values and padding. Repeat with an unsampled guest
pixel changed, RGB-only clear, depth, invalidated memory, overlap, partial MSAA range and
command errors. Verify no stale writeback and recovery after a fresh clear.

Change just constants (same IDs, new pixels), then code or pipeline state
(different pipeline). Try KIL with an undefined condition, missing END, mismatched varying,
truncated array, restart, a second range, unsupported target and missing
clear. Expect throttled skips, **no geometry pass** for rejected cases and
no stale draw on recovery. Stress more than 64 functions and 128 pipelines.

### Stage 11 capture checks

1. Keep dither off. Feed R0 and H0 alpha ramps around 0, 1/255, 127/255 and
   1 to each compare on both color formats. Test both precision paths, RGB-only
   writes, blending, and KIL followed by a derivative. Change only the reference
   on consecutive draws. Inspect the generated MSL, PSO reuse and preserved
   color, depth and stencil on discarded pixels.
2. Clear Z24S8 to known bytes. Use opposite windings, then reverse front face.
   Exercise stencil failure, depth failure and pass with distinct references
   and complementary masks. Check clamp vs wrap at 0/255, one-sided mirroring,
   zero write mask, stencil-only draws after an S-only clear, and depth-only
   use preserving S. Repeat at 2× and 4×. Inspect a subsequent masked clear;
   nonuniform bits must never be reconstructed from the old clear value.
3. Load A0/A1 from fractional positive and negative inputs, address c467,
   468, 511 and wrapped c0 and mix in a direct read. Change constants on a
   cache hit. Check CC0/1 swizzles and preserved lanes against Vulkan.
4. Run `test_loops` variants with a changing CC, conditional BRK, KIL and
   explicit TXL/TXD. Inspect 0, 1 and 64 iterations. Try 65, an implicit TEX,
   a jump into a literal, an undefined address, Z16 stencil, uninitialized S,
   bad enums and reset dither. Confirm no draw commit, stale geometry or
   fallback, then recover on the next valid draw. Stress both 128-entry maps.

### Stage 10 capture checks

1. Run the host `test_flow` bytecode with TEX0.X crossing zero. Expect
   negative X to select the literal and nonnegative X white. Change only
   the literal. Then use the conditional KIL fixture over a colored clear;
   discarded pixels must not update depth or color. Check X/Y UV ramps
   with DDX/DDY and known scale, PK2/UP2 on `(1,-2)` and scalar VP RCP
   on a non-X swizzle. Try a branch into the literal or a derivative in
   one arm and check that no draw is committed.
2. Move the 2×2 pitched example to `FORMAT=0x0001A52A`, IO `0x000FFFF8`
   across two contiguous mapped pages. Compare pixels with local memory.
   Change the second-page texel. Unmap that page, remap it noncontiguously,
   or bind a main tile across the tail: expect a skipped draw. Restore
   contiguous mappings and repeat with cube and volume mips. Clear and
   draw into a separate host DMA A8R8G8B8 target with padding. Flush,
   inspect ARGB and untouched padding, then sample the flushed bytes.
   Remap before a flush; no old target may write into a new mapping.
3. Repeat the 64×64 triangle with linear local AA modes 3, 4 and 5,
   color pitch 512, AA control `0xFFFF0001` and a matching cleared depth
   attachment. Inspect multisampled load/store across two draws, then
   `expand_samples` on a read flush, blit or exact 128×64 / 128×128 flip.
   Check the last sample row, alpha, distinct edge samples and X-fastest
   order. Try an unsupported device count, short pitch, scissored clear or
   partial sample mask, then recover with a fresh supported clear.
4. Enable native UI and trigger a notification over a letterboxed frame.
   Inspect text, solid panels, raw RGBA images, virtual clip edges, pulse,
   rotation and window-space positioning. Expect one load/store pass after
   scanout, no changes to guest bytes and a single present. Remove views,
   exercise a second font page, miss a drawable and disable native UI for
   the no-overlay baseline. Verify no stale glyphs or in-flight mutation.

Enable Metal API Validation on device. Select Metal, restart, and verify
`Guest clears, limited draws, mip sampling, color transfers and scanout ready`.
Use a guest CPU-written pattern with distinct
corner colors, zero X bytes and non-black padding. Flip alternating buffers in
both AV orders. Verify orientation, colors, opaque output and centered black
bars. Capture a valid frame without overlays: one clear/store pass, zero draws, one blit and one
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
| Textures | Validate cube orientation, volume filtering, color remaps, gradients and anisotropy on device; extend tiled/scattered memory and compressed volume support | 2–4 weeks |
| Surfaces | Track color/depth aliases and cache invalidation; pass guest clear, blit and readback tests | 3–6 weeks |
| Shaders | Validate compiled subset and bindings; expand precision, control flow, texture and export support | 4–8 weeks |
| Geometry and pipeline cache | Validate first draws, then expand fetch modes, fixed-function coverage, batching and cache policy | 3–6 weeks |
| Compatibility | Validate synchronization, queries, MSAA and memory pressure against captures; enable each flag only after tests | 6–12+ weeks |
