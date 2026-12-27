#include "stdafx.h"
#include "MTLGSRender.h"
#include "MTLScanout.h"
#include "Emu/Cell/Modules/cellVideoOut.h"
#include "Emu/Memory/vm.h"
#include "Emu/RSX/Core/RSXRendererFactory.h"
#include "Emu/RSX/GSFrameBase.h"
#include "Emu/RSX/RSXThread.h"
#include "Emu/system_config.h"
#include "Utilities/deferred_op.hpp"
#include "util/asm.hpp"

#include <chrono>
#include <new>

#import <Metal/Metal.h>
#import <QuartzCore/CAMetalLayer.h>
#import <dispatch/dispatch.h>

namespace
{
	constexpr usz frames_in_flight = 3;
	static_assert(static_cast<u8>(mtl::scanout::format::xrgb) == CELL_VIDEO_OUT_BUFFER_COLOR_FORMAT_X8R8G8B8);
	static_assert(static_cast<u8>(mtl::scanout::format::xbgr) == CELL_VIDEO_OUT_BUFFER_COLOR_FORMAT_X8B8G8R8);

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
	std::unique_ptr<u8[]> snapshot;
	u32 capacity = 0;
	std::chrono::steady_clock::time_point next_warning{};

	const char* prepare_scanout(const rsx::context* ctx, u32 index, id<MTLTexture> target, upload_slot& slot, areau& region)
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

		m_metal = std::move(state);
		rsx_log.notice("Metal: Guest scanout presenter ready");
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

void MTLGSRender::emit_geometry(u32)
{
	// TODO: Upload RSX textures and track aliased color/depth surfaces per context.
	// TODO: Decompile vertex and fragment programs to MSL 2.4.
	// TODO: Build a pipeline cache keyed by shaders, layout, formats and blend state before encoding draws.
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

		auto& slot = m_metal->slots[m_metal->next_slot];
		dispatch_semaphore_t ready = slot.ready;
		dispatch_semaphore_wait(ready, DISPATCH_TIME_FOREVER);
		bool submitted = false;
		utils::deferred_op release([&]()
		{
			if (!submitted)
				dispatch_semaphore_signal(ready);
		});

		id<CAMetalDrawable> drawable = [m_metal->layer nextDrawable];
		if (!drawable.texture || !m_frame->shown())
			return false;

		areau region;
		const char* failure = m_metal->prepare_scanout(m_ctx, index, drawable.texture, slot, region);
		MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
		MTLRenderPassColorAttachmentDescriptor* color = pass.colorAttachments[0];
		color.texture = drawable.texture;
		color.loadAction = MTLLoadActionClear;
		color.storeAction = MTLStoreActionStore;
		color.clearColor = failure ? MTLClearColorMake(0.04, 0.12, 0.24, 1.0) : MTLClearColorMake(0, 0, 0, 1);

		id<MTLCommandBuffer> commands = [m_metal->queue commandBuffer];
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
				[blit copyFromTexture:slot.texture sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0)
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

		[commands addCompletedHandler:^(id<MTLCommandBuffer> completed) {
			if (completed.status == MTLCommandBufferStatusError)
				rsx_log.error("Metal: command buffer failed");
			dispatch_semaphore_signal(ready);
		}];
		[commands presentDrawable:drawable];
		[commands commit];
		submitted = true;
		m_metal->next_slot = (m_metal->next_slot + 1) % frames_in_flight;
		return true;
	}
}

std::string MTLGSRender::configured_logical_id() const
{
	return rsx::resolve_render_backend_type(g_cfg.video.renderer) == video_renderer::metal ? logical_id() : "";
}
