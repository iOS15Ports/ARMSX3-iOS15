#include "stdafx.h"
#include "MTLGSRender.h"
#include "MTLScanout.h"
#include "MTLShader.h"
#include "MTLSurface.h"
#include "Emu/Cell/Modules/cellVideoOut.h"
#include "Emu/Memory/vm.h"
#include "Emu/RSX/Core/RSXRendererFactory.h"
#include "Emu/RSX/GSFrameBase.h"
#include "Emu/RSX/RSXThread.h"
#include "Emu/RSX/rsx_methods.h"
#include "Emu/system_config.h"
#include "util/asm.hpp"

#include <atomic>
#include <chrono>
#include <map>
#include <new>

#import <Metal/Metal.h>
#import <QuartzCore/CAMetalLayer.h>
#import <dispatch/dispatch.h>

namespace
{
	constexpr usz frames_in_flight = 3;
	static_assert(static_cast<u8>(mtl::scanout::format::xrgb) == CELL_VIDEO_OUT_BUFFER_COLOR_FORMAT_X8R8G8B8);
	static_assert(static_cast<u8>(mtl::scanout::format::xbgr) == CELL_VIDEO_OUT_BUFFER_COLOR_FORMAT_X8B8G8R8);

	id<MTLLibrary> compile_library(id<MTLDevice> device, NSString* source, NSError** error)
	{
		MTLCompileOptions* options = [MTLCompileOptions new];
		options.languageVersion = MTLLanguageVersion2_4;
		return [device newLibraryWithSource:source options:options error:error];
	}

	id<MTLComputePipelineState> make_scanout_pipeline(id<MTLDevice> device)
	{
		NSString* source = @R"metal(
#include <metal_stdlib>
using namespace metal;
kernel void fit_scanout(texture2d<float, access::read> image [[texture(0)]],
                        texture2d<float, access::write> output [[texture(1)]],
                        uint2 pixel [[thread_position_in_grid]])
{
	const uint2 size(output.get_width(), output.get_height());
	if (any(pixel >= size))
		return;
	const uint2 input_size(image.get_width(), image.get_height());
	const uint2 sample_pixel = ((2u * pixel + 1u) * input_size) / (2u * size);
	output.write(float4(image.read(sample_pixel).rgb, 1.f), pixel);
}
)metal";
		NSError* error = nil;
		id<MTLLibrary> library = compile_library(device, source, &error);
		id<MTLFunction> function = [library newFunctionWithName:@"fit_scanout"];
		id<MTLComputePipelineState> pipeline = function ? [device newComputePipelineStateWithFunction:function error:&error] : nil;
		if (!pipeline)
			rsx_log.warning("Metal: GPU scanout conversion unavailable: %s", error ? error.localizedDescription.UTF8String : "no kernel");
		return pipeline;
	}

	struct guest_function
	{
		id<MTLLibrary> library = nil;
		id<MTLFunction> function = nil;

		explicit operator bool() const { return library && function; }
	};

	u16 simple_textures(const rsx::rsx_state& regs)
	{
		u16 mask = 0;
		for (u32 index = 0; index < regs.fragment_textures.size(); ++index)
		{
			const auto& texture = regs.fragment_textures[index];
			const u32 dimension = (regs.registers[NV4097_SET_TEXTURE_FORMAT + index * 8] >> 4) & 15;
			if (texture.enabled() && dimension == static_cast<u32>(rsx::texture_dimension::dimension2d) && !texture.cubemap() &&
				(texture.format() & ~CELL_GCM_TEXTURE_LN) == CELL_GCM_TEXTURE_A8R8G8B8 && texture.remap() == RSX_TEXTURE_REMAP_IDENTITY &&
				!texture.alpha_kill_enabled() && !texture.gamma() && !texture.argb_signed() && !texture.unsigned_remap() && !texture.bias())
				mask |= 1u << index;
		}
		return mask;
	}

	struct render_target
	{
		id<MTLTexture> texture = nil;
		mtl::surface_contents contents{};
		mtl::color_tag tag{};
	};

	bool read_pixel(u32 address, u32& value)
	{
		return vm::try_access(address, &value, sizeof(value), false);
	}

	id<MTLTexture> make_target(id<MTLDevice> device, mtl::pixel_format format, u32 width, u32 height)
	{
		MTLPixelFormat pixel_format;
		switch (format)
		{
		case mtl::pixel_format::bgra8: pixel_format = MTLPixelFormatBGRA8Unorm; break;
		case mtl::pixel_format::rgba8: pixel_format = MTLPixelFormatRGBA8Unorm; break;
		case mtl::pixel_format::depth32: pixel_format = MTLPixelFormatDepth32Float; break;
		case mtl::pixel_format::depth32_stencil8: pixel_format = MTLPixelFormatDepth32Float_Stencil8; break;
		default: return nil;
		}

		MTLTextureDescriptor* descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:pixel_format
			width:width height:height mipmapped:NO];
		descriptor.storageMode = MTLStorageModePrivate;
		descriptor.usage = MTLTextureUsageRenderTarget;
		if (format == mtl::pixel_format::bgra8 || format == mtl::pixel_format::rgba8)
			descriptor.usage |= MTLTextureUsageShaderRead;
		return [device newTextureWithDescriptor:descriptor];
	}

	void set_clear(MTLRenderPassDescriptor* pass, usz index, id<MTLTexture> texture, const mtl::clear_plan& plan, bool full)
	{
		const auto& values = plan.contents;
		if (plan.mask & RSX_GCM_CLEAR_COLOR_RGBA_MASK)
		{
			MTLRenderPassColorAttachmentDescriptor* color = pass.colorAttachments[index];
			color.texture = texture;
			color.loadAction = MTLLoadActionClear;
			color.storeAction = MTLStoreActionStore;
			color.clearColor = MTLClearColorMake(values.rgba[0] / 255., values.rgba[1] / 255., values.rgba[2] / 255., values.rgba[3] / 255.);
			return;
		}

		const auto load_action = [&](u32 aspect)
		{
			if (!full || (plan.mask & aspect))
				return MTLLoadActionClear;
			return (values.defined & aspect) ? MTLLoadActionLoad : MTLLoadActionDontCare;
		};
		pass.depthAttachment.texture = texture;
		pass.depthAttachment.loadAction = load_action(RSX_GCM_CLEAR_DEPTH_BIT);
		pass.depthAttachment.storeAction = MTLStoreActionStore;
		pass.depthAttachment.clearDepth = values.depth;
		if (texture.pixelFormat == MTLPixelFormatDepth32Float_Stencil8)
		{
			pass.stencilAttachment.texture = texture;
			pass.stencilAttachment.loadAction = load_action(RSX_GCM_CLEAR_STENCIL_BIT);
			pass.stencilAttachment.storeAction = MTLStoreActionStore;
			pass.stencilAttachment.clearStencil = values.stencil;
		}
	}

	struct upload_slot
	{
		dispatch_semaphore_t ready = dispatch_semaphore_create(1);
		id<MTLTexture> texture = nil;

		bool resize(id<MTLDevice> device, u32 width, u32 height)
		{
			if (texture && texture.width == width && texture.height == height)
				return true;

			const auto alignment = [device minimumLinearTextureAlignmentForPixelFormat:MTLPixelFormatBGRA8Unorm];
			if (!alignment)
				return false;

			const auto pitch = utils::align(width * 4, alignment);
			MTLTextureDescriptor* descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
				width:width height:height mipmapped:NO];
			descriptor.storageMode = MTLStorageModeShared;
			descriptor.usage = MTLTextureUsageShaderWrite;
			id<MTLBuffer> buffer = [device newBufferWithLength:pitch * height options:MTLResourceStorageModeShared];
			texture = [buffer newTextureWithDescriptor:descriptor offset:0 bytesPerRow:pitch];
			return texture != nil;
		}
	};
}

struct MTLGSRender::metal_state
{
	CAMetalLayer* layer = nil;
	id<MTLDevice> device = nil;
	id<MTLCommandQueue> queue = nil;
	std::array<upload_slot, frames_in_flight> slots{};
	usz next_slot = 0;
	std::atomic_bool command_failed{false};
	mtl::framebuffer bound{};
	mtl::surface_cache<render_target> surfaces;
	mtl::shader::function_cache<guest_function> functions;
	std::optional<mtl::pipeline_key> pending_pipeline;
	std::map<mtl::pipeline_key, id<MTLRenderPipelineState>> pipelines;
	id<MTLComputePipelineState> scanout_pipeline = nil;
	std::unique_ptr<u8[]> snapshot;
	u32 capacity = 0;
	std::chrono::steady_clock::time_point next_warning{};
	std::chrono::steady_clock::time_point next_surface_warning{};
	std::chrono::steady_clock::time_point next_shader_warning{};

	void warn_shader(const char* stage, const char* reason)
	{
		const auto now = std::chrono::steady_clock::now();
		if (now >= next_shader_warning)
		{
			rsx_log.warning("Metal: skipping guest %s: %s", stage, reason);
			next_shader_warning = now + std::chrono::seconds(5);
		}
	}

	void prepare_shaders(const rsx::context& ctx)
	{
		using namespace mtl::shader;
		const auto& regs = *ctx.register_state;
		if (ctx.fb.layout.target != rsx::surface_target::surface_a || !bound[0].address ||
			regs.registers[NV4097_SET_SHADE_MODE] != CELL_GCM_SMOOTH || regs.clip_planes_mask() || regs.two_side_light_en() ||
			regs.point_sprite_enabled() || regs.polygon_stipple_enabled() || regs.registers[NV4097_SET_ALPHA_TEST_ENABLE] ||
			regs.msaa_alpha_to_coverage_enabled() || regs.framebuffer_srgb_enabled() || regs.surface_is_swizzle_remapped())
			return warn_shader("shader pair", "unsupported target or shader state");

		const u32 start = regs.transform_program_start();
		if (start >= regs.transform_program.size() / 4)
			return warn_shader("VP", "invalid entry point");

		const auto [offset, location] = regs.shader_program_address();
		const u32 local_size = ctx.rsxthr->local_mem_size;
		if (location != CELL_GCM_LOCATION_LOCAL || offset % 16 || local_size > mtl::scanout::max_local_bytes || offset >= local_size)
			return warn_shader("FP", "invalid or non-local address");
		const u32 bytes = std::min(fragment_bytes, local_size - offset) & ~15u;
		std::array<u32, fragment_bytes / sizeof(u32)> snapshot;
		if (!bytes || !vm::try_access(rsx::constants::local_mem_base + offset, snapshot.data(), bytes, false))
			return warn_shader("FP", "unreadable program");

		const auto compile = [&](stage type, const std::string& source, std::string& failure) -> guest_function
		{
			NSError* error = nil;
			NSString* text = [NSString stringWithUTF8String:source.c_str()];
			id<MTLLibrary> library = text ? compile_library(device, text, &error) : nil;
			NSString* name = type == stage::vertex ? @"rsx_vertex" : @"rsx_fragment";
			id<MTLFunction> function = [library newFunctionWithName:name];
			if (!function)
			{
				const char* reason = error.localizedDescription.UTF8String;
				failure = reason ? reason : "Metal library or entry point unavailable";
				return {};
			}
			rsx_log.trace("Metal: compiled guest function %s", name.UTF8String);
			return {library, function};
		};

		const state vp{stage::vertex, regs.vertex_attrib_output_mask()};
		const state fp{stage::fragment, 0, regs.shader_control() & (CELL_GCM_SHADER_CONTROL_32_BITS_EXPORTS |
			CELL_GCM_SHADER_CONTROL_DEPTH_EXPORT | RSX_SHADER_CONTROL_USES_KIL), simple_textures(regs), regs.texcoord_control_mask()};
		const auto& vertex = functions.get({vp, std::span(regs.transform_program).subspan(start * 4)}, compile);
		const auto& fragment = functions.get({fp, std::span(snapshot).first(bytes / sizeof(u32))}, compile);
		if (!vertex.resource) return warn_shader("VP", vertex.error.c_str());
		if (!fragment.resource) return warn_shader("FP", fragment.error.c_str());
		pending_pipeline = mtl::prepare_pipeline(vertex, fragment, bound);
		if (!pending_pipeline) return warn_shader("shader pair", "unmatched stage inputs");
		rsx_log.trace("Metal: prepared guest shader pair VP=0x%llx FP=0x%llx (no draw)", pending_pipeline->vertex_shader, pending_pipeline->fragment_shader);
	}

	struct submission
	{
		metal_state& state;
		upload_slot& slot;
		bool submitted = false;

		explicit submission(MTLGSRender& owner)
			: state(*owner.m_metal), slot(state.slots[state.next_slot])
		{
			dispatch_semaphore_wait(slot.ready, DISPATCH_TIME_FOREVER);
			const auto invalidated = owner.m_invalidated.exchange({});
			if (state.command_failed.exchange(false))
				state.surfaces = {};
			else if (invalidated.valid())
				state.surfaces.invalidate(invalidated.start, u64{invalidated.end} + 1);
		}

		submission(const submission&) = delete;

		~submission()
		{
			if (!submitted)
				dispatch_semaphore_signal(slot.ready);
		}

		void commit(id<MTLCommandBuffer> commands)
		{
			dispatch_semaphore_t ready = slot.ready;
			auto* failed = &state.command_failed;
			[commands addCompletedHandler:^(id<MTLCommandBuffer> completed) {
				if (completed.status == MTLCommandBufferStatusError)
				{
					failed->store(true);
					rsx_log.error("Metal: command buffer failed");
				}
				dispatch_semaphore_signal(ready);
			}];
			[commands commit];
			submitted = true;
			state.next_slot = (state.next_slot + 1) % frames_in_flight;
		}
	};

	void warn_surface(const char* reason)
	{
		const auto now = std::chrono::steady_clock::now();
		if (now >= next_surface_warning)
		{
			rsx_log.warning("Metal: skipping guest attachment: %s", reason);
			next_surface_warning = now + std::chrono::seconds(5);
		}
	}

	bool encode_clear(id<MTLCommandBuffer> commands, const rsx::clear_state& clear, const rsx::scissor_state& region, bool full)
	{
		const u32 width = region.x2 - region.x1, height = region.y2 - region.y1;
		MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
		struct region_copy
		{
			id<MTLTexture> source, destination;
		};
		std::array<region_copy, std::tuple_size_v<mtl::framebuffer>> copies{};
		usz pass_bytes = 0;
		for (usz index = 0; index < bound.size(); ++index)
		{
			const auto& key = bound[index];
			if (!key.address || !mtl::clear_mask(key, clear))
				continue;

			auto* target = surfaces.find(key);
			mtl::color_tag tag{};
			if (key.color != rsx::surface_color_format{})
			{
				const auto sample = mtl::sample_color(key.address, key, read_pixel);
				if (!sample)
				{
					surfaces.invalidate(key.address, key.end());
					warn_surface("unreadable guest color surface");
					continue;
				}
				tag = *sample;
				if (target && target->tag != tag)
					target->contents = {};
			}
			const auto plan = mtl::plan_clear(key, clear, full, target ? target->contents : mtl::surface_contents{});
			if (!plan)
			{
				surfaces.invalidate(key.address, key.end());
				warn_surface("mask or scissor needs unavailable previous contents");
				continue;
			}
			const usz remaining = surfaces.byte_limit - pass_bytes;
			id<MTLTexture> texture = target ? target->texture : nil;
			if (!texture && key.texture_bytes() <= remaining)
				texture = make_target(device, key.format(), key.width, key.height);
			const usz bytes = std::max<usz>(texture.allocatedSize, key.texture_bytes());
			if (!texture || bytes > remaining)
			{
				surfaces.invalidate(key.address, key.end());
				warn_surface("texture allocation failed or exceeds cache budget");
				continue;
			}
			if (!target)
				target = surfaces.insert(key, {texture}, bytes);

			id<MTLTexture> attachment = texture;
			if (!full)
			{
				attachment = make_target(device, key.format(), width, height);
				if (!attachment)
					return false;
				copies[index] = {attachment, texture};
			}
			set_clear(pass, index, attachment, *plan, full);
			target->contents = plan->contents;
			target->tag = tag;
			pass_bytes += bytes;
		}

		if (!pass_bytes)
			return false;
		id<MTLRenderCommandEncoder> encoder = [commands renderCommandEncoderWithDescriptor:pass];
		if (!encoder)
			return false;
		[encoder endEncoding];
		if (!full)
		{
			id<MTLBlitCommandEncoder> blit = [commands blitCommandEncoder];
			if (!blit)
				return false;
			for (const auto& copy : copies)
			{
				if (copy.source)
					[blit copyFromTexture:copy.source sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0)
						sourceSize:MTLSizeMake(width, height, 1) toTexture:copy.destination destinationSlice:0 destinationLevel:0
						destinationOrigin:MTLOriginMake(region.x1, region.y1, 0)];
			}
			[blit endEncoding];
		}
		return true;
	}

	const char* prepare_scanout(const rsx::context* ctx, u32 index, id<MTLTexture> target, id<MTLCommandBuffer> commands,
		upload_slot& slot, areau& region, id<MTLTexture> __strong& source)
	{
		if (!ctx || !ctx->rsxthr || index >= std::size(ctx->display_buffers) || index >= ctx->display_buffers_count)
			return "unregistered buffer";

		const auto buffer = ctx->display_buffers[index];
		const auto& av = g_fxo->get<rsx::avconf>();
		const bool configured = av.state.load() != 0;
		rsx::avconf display;
		if (configured)
		{
			const auto frame = av.video_frame_size();
			display.resolution_x = frame.width;
			display.resolution_y = frame.height;
			display.aspect = av.aspect;
			display.format = av.format;
		}

		const auto color = static_cast<mtl::scanout::format>(display.format);
		const auto image = mtl::scanout::validate(buffer, color, ctx->rsxthr->local_mem_size,
			configured ? display.resolution_x : mtl::scanout::max_dimension, configured ? display.resolution_y : mtl::scanout::max_dimension);
		if (!image.bytes)
			return "invalid local range, dimensions, pitch or format";

		if ((display.aspect != CELL_VIDEO_OUT_ASPECT_4_3 && display.aspect != CELL_VIDEO_OUT_ASPECT_16_9) ||
			target.width > mtl::scanout::max_dimension || target.height > mtl::scanout::max_dimension ||
			target.framebufferOnly || target.pixelFormat != MTLPixelFormatBGRA8Unorm)
			return "unsupported video mode or drawable size";

		const size2u output{static_cast<u32>(target.width), static_cast<u32>(target.height)};
		region = display.aspect_convert_region({image.width, image.height}, output);
		if (region.x1 >= region.x2 || region.y1 >= region.y2 || region.x2 > output.width || region.y2 > output.height)
			return "invalid display region";

		const u32 address = rsx::get_address(ctx, buffer.offset, CELL_GCM_LOCATION_LOCAL, image.bytes);
		if (!address)
			return "unmapped local address";

		if (auto* surface = surfaces.find_if([&](const auto& key) { return key.matches(address, image); }))
		{
			if (mtl::sample_color(address, image, read_pixel) != surface->tag)
			{
				surfaces.invalidate(address, u64{address} + image.bytes);
			}
			else if (surface->contents.direct_blit(image, region.width(), region.height()))
			{
				source = surface->texture;
				return nullptr;
			}
			else if (scanout_pipeline && slot.resize(device, region.width(), region.height()))
			{
				if (id<MTLComputeCommandEncoder> fit = [commands computeCommandEncoder])
				{
					[fit setComputePipelineState:scanout_pipeline];
					[fit setTexture:surface->texture atIndex:0];
					[fit setTexture:slot.texture atIndex:1];
					[fit dispatchThreadgroups:MTLSizeMake((region.width() + 7) / 8, (region.height() + 7) / 8, 1)
						threadsPerThreadgroup:MTLSizeMake(8, 8, 1)];
					[fit endEncoding];
					source = slot.texture;
					return nullptr;
				}
			}
		}

		if (!image.can_snapshot())
			return "guest snapshot exceeds size limit";
		if (capacity < image.bytes)
		{
			snapshot.reset(new (std::nothrow) u8[image.bytes]);
			capacity = snapshot ? image.bytes : 0;
		}
		if (!snapshot || !vm::try_access(address, snapshot.get(), image.bytes, false))
			return "could not snapshot local memory";

		if (!slot.resize(device, region.width(), region.height()))
			return "could not allocate upload texture";

		id<MTLBuffer> storage = slot.texture.buffer;
		if (!storage.contents || !mtl::scanout::copy_bgra(image, {snapshot.get(), image.bytes},
			{static_cast<u8*>(storage.contents), storage.length}, region.width(), region.height(), slot.texture.bufferBytesPerRow))
			return "invalid upload storage";

		source = slot.texture;
		return nullptr;
	}
};

MTLGSRender::MTLGSRender(rsx::context* ctx, rsx::display_output* output) noexcept
	: render_backend(ctx, output)
{
}

MTLGSRender::~MTLGSRender()
{
	on_shutdown();
}

bool MTLGSRender::prepare_layer(void* native_layer)
{
	CAMetalLayer* layer = (__bridge CAMetalLayer*)native_layer;
	if (![layer isKindOfClass:[CAMetalLayer class]])
	{
		rsx_log.error("Metal: expected a CAMetalLayer");
		return false;
	}

	id<MTLDevice> device = MTLCreateSystemDefaultDevice();
	if (!device)
	{
		rsx_log.error("Metal: no device available");
		return false;
	}

	layer.device = device;
	layer.pixelFormat = MTLPixelFormatBGRA8Unorm;
	layer.framebufferOnly = NO;
	layer.maximumDrawableCount = frames_in_flight;
	layer.allowsNextDrawableTimeout = YES;
	layer.presentsWithTransaction = NO;
	return true;
}

void MTLGSRender::on_init()
{
	if (m_metal)
		return;

	@autoreleasepool
	{
		void* native_layer = m_frame ? m_frame->native_metal_layer() : nullptr;
		auto state = std::make_unique<metal_state>();
		state->layer = (__bridge CAMetalLayer*)native_layer;
		state->device = state->layer.device;
		if (!state->device)
		{
			rsx::request_device_lost_shutdown("Metal: no prepared layer on the display output");
			return;
		}

		state->queue = [state->device newCommandQueue];
		if (!state->queue || std::any_of(state->slots.begin(), state->slots.end(), [](const upload_slot& slot) { return !slot.ready; }))
		{
			rsx::request_device_lost_shutdown("Metal: failed to initialize the presentation queue");
			return;
		}

		state->scanout_pipeline = make_scanout_pipeline(state->device);
		m_metal = std::move(state);
		rsx_log.notice("Metal: Guest clears and scanout ready (no draws)");
	}
}

void MTLGSRender::on_shutdown()
{
	if (!m_metal)
		return;

	for (const auto& slot : m_metal->slots)
	{
		dispatch_semaphore_wait(slot.ready, DISPATCH_TIME_FOREVER);
		dispatch_semaphore_signal(slot.ready);
	}

	m_metal.reset();
}

rsx::device_status MTLGSRender::check_device_status() const
{
	return m_metal ? rsx::device_status::ok : rsx::device_status::lost;
}

void MTLGSRender::on_unbind_context(rsx::context*)
{
	if (m_metal)
	{
		m_metal->bound = {};
		m_metal->surfaces = {};
		m_metal->pending_pipeline.reset();
	}
}

bool MTLGSRender::is_framebuffer_bound() const
{
	return m_metal && std::any_of(m_metal->bound.begin(), m_metal->bound.end(), [](const auto& key) { return key.address != 0; });
}

bool MTLGSRender::on_framebuffer_bound(const rsx::framebuffer_layout& layout)
{
	if (!m_metal || !m_ctx || !m_ctx->rsxthr)
		return false;

	const auto keys = mtl::attachments(layout);
	m_metal->pending_pipeline.reset();
	m_metal->bound = {};
	for (usz index = 0; index < keys.size(); ++index)
	{
		const auto& key = keys[index];
		auto& info = index == keys.size() - 1 ? m_ctx->fb.depth_surface_info : m_ctx->fb.surface_info[index];
		info = {};
		if (!key.address)
			continue;

		if (!mtl::can_bind(layout, keys, index, m_ctx->rsxthr->local_mem_size))
		{
			const u64 span = u64{key.pitch} * key.height * layout.aa_factors[1];
			m_metal->surfaces.invalidate(key.address, key.address + std::max<u64>(span, 1));
			m_metal->warn_surface("unsupported layout, alias or local memory range");
			continue;
		}

		m_metal->surfaces.invalidate(key.address, key.end(), &key);
		m_metal->bound[index] = key;
		info.address = key.address;
		info.pitch = key.pitch;
		info.width = key.width;
		info.height = key.height;
		info.color_format = key.color;
		info.depth_format = key.depth;
		info.bpp = key.guest_bpp();
		info.samples = 1;
		info.calculate_memory_range(1, 1);
	}
	return is_framebuffer_bound();
}

void MTLGSRender::begin_draw()
{
	if (!m_metal)
		return;
	m_metal->pending_pipeline.reset();
	if (!m_ctx || !m_ctx->rsxthr || !m_ctx->register_state || !m_ctx->graphics_state.test(rsx::rtt_config_valid))
		return;
	@autoreleasepool
	{
		m_metal->prepare_shaders(*m_ctx);
	}
}

void MTLGSRender::on_invalidate_memory_range(rsx::context*, const utils::address_range32& range, rsx::invalidation_cause)
{
	if (range.valid() && range.end >= rsx::constants::local_mem_base)
		m_invalidated.atomic_op([&](utils::address_range32& pending) { pending.set_min_max(range); });
}

void MTLGSRender::write_barrier(u32 address, u32 length)
{
	if (m_metal && length)
		m_metal->surfaces.invalidate(address, u64{address} + length);
}

bool MTLGSRender::scaled_image_from_memory(const rsx::blit_src_info&, const rsx::blit_dst_info& dst, bool)
{
	if (m_metal)
		m_metal->surfaces.invalidate_blit(dst);
	return false;
}

void MTLGSRender::clear()
{
	if (!is_framebuffer_bound())
		return;

	const auto& layout = m_ctx->fb.layout;
	const auto region = mtl::clear_region(layout, m_ctx->draw_state.scissor);
	if (!region.x2 || !region.y2)
		return;
	const bool full = !region.x1 && !region.y1 && region.x2 == layout.width && region.y2 == layout.height;
	@autoreleasepool
	{
		metal_state::submission work(*this);
		id<MTLCommandBuffer> commands = [m_metal->queue commandBuffer];
		if (commands && m_frame && m_frame->shown() && m_metal->encode_clear(commands, m_ctx->draw_state.clear, region, full) && m_frame->shown())
		{
			work.commit(commands);
			return;
		}
		for (const auto& key : m_metal->bound)
		{
			if (key.address && mtl::clear_mask(key, m_ctx->draw_state.clear))
				m_metal->surfaces.invalidate(key.address, key.end());
		}
	}
}

void MTLGSRender::emit_geometry(u32)
{
}

bool MTLGSRender::present_frame(const rsx::display_flip_info_t& info)
{
	if (!m_frame)
	{
		return false;
	}

	const bool presented = m_metal && !info.skip_frame && m_frame->shown() && present_buffer(info.buffer);
	m_frame->flip(m_context, !presented);
	return presented;
}

bool MTLGSRender::present_buffer(u32 index)
{
	@autoreleasepool
	{
		if (m_frame->client_width() < 1 || m_frame->client_height() < 1)
		{
			return false;
		}

		metal_state::submission work(*this);

		id<CAMetalDrawable> drawable = [m_metal->layer nextDrawable];
		if (!drawable.texture || !m_frame->shown())
			return false;

		areau region;
		id<MTLCommandBuffer> commands = [m_metal->queue commandBuffer];
		if (!commands)
			return false;
		id<MTLTexture> source = nil;
		const char* failure = m_metal->prepare_scanout(m_ctx, index, drawable.texture, commands, work.slot, region, source);
		MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
		MTLRenderPassColorAttachmentDescriptor* color = pass.colorAttachments[0];
		color.texture = drawable.texture;
		color.loadAction = MTLLoadActionClear;
		color.storeAction = MTLStoreActionStore;
		color.clearColor = failure ? MTLClearColorMake(0.04, 0.12, 0.24, 1.0) : MTLClearColorMake(0, 0, 0, 1);

		id<MTLRenderCommandEncoder> encoder = [commands renderCommandEncoderWithDescriptor:pass];
		if (!encoder)
		{
			rsx_log.error("Metal: could not encode the clear pass");
			return false;
		}
		[encoder endEncoding];

		if (!failure)
		{
			id<MTLBlitCommandEncoder> blit = [commands blitCommandEncoder];
			if (blit)
			{
				[blit copyFromTexture:source sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0)
					sourceSize:MTLSizeMake(region.width(), region.height(), 1) toTexture:drawable.texture
					destinationSlice:0 destinationLevel:0 destinationOrigin:MTLOriginMake(region.x1, region.y1, 0)];
				[blit endEncoding];
			}
			else
			{
				failure = "could not encode blit";
			}
		}
		if (failure && std::chrono::steady_clock::now() >= m_metal->next_warning)
		{
			rsx_log.warning("Metal: clearing instead of scanning out buffer %u: %s", index, failure);
			m_metal->next_warning = std::chrono::steady_clock::now() + std::chrono::seconds(5);
		}

		if (!m_frame->shown())
			return false;

		[commands presentDrawable:drawable];
		work.commit(commands);
		return true;
	}
}

std::string MTLGSRender::configured_logical_id() const
{
	return rsx::resolve_render_backend_type(g_cfg.video.renderer) == video_renderer::metal ? logical_id() : "";
}
