#include "stdafx.h"
#include "MTLGSRender.h"
#include "Emu/RSX/Core/RSXRendererFactory.h"
#include "Emu/RSX/GSFrameBase.h"
#include "Emu/RSX/RSXThread.h"
#include "Emu/system_config.h"

#import <Metal/Metal.h>
#import <QuartzCore/CAMetalLayer.h>
#import <dispatch/dispatch.h>

namespace
{
	constexpr long frames_in_flight = 3;
}

struct MTLGSRender::metal_state
{
	CAMetalLayer* layer = nil;
	id<MTLDevice> device = nil;
	id<MTLCommandQueue> queue = nil;
	dispatch_semaphore_t slots = dispatch_semaphore_create(frames_in_flight);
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
	layer.framebufferOnly = YES;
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
		if (!state->queue || !state->slots)
		{
			rsx::request_device_lost_shutdown("Metal: failed to initialize the presentation queue");
			return;
		}

		m_metal = std::move(state);
		rsx_log.notice("Metal: Clear-only presenter ready");
	}
}

void MTLGSRender::on_shutdown()
{
	if (!m_metal)
		return;

	for (long slot = 0; slot < frames_in_flight; ++slot)
		dispatch_semaphore_wait(m_metal->slots, DISPATCH_TIME_FOREVER);
	for (long slot = 0; slot < frames_in_flight; ++slot)
		dispatch_semaphore_signal(m_metal->slots);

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

	const bool presented = m_metal && !info.skip_frame && m_frame->shown() && present_clear();
	m_frame->flip(m_context, !presented);
	return presented;
}

bool MTLGSRender::present_clear()
{
	@autoreleasepool
	{
		if (m_frame->client_width() < 1 || m_frame->client_height() < 1)
		{
			return false;
		}

		dispatch_semaphore_t slots = m_metal->slots;
		dispatch_semaphore_wait(slots, DISPATCH_TIME_FOREVER);
		id<CAMetalDrawable> drawable = [m_metal->layer nextDrawable];
		if (!drawable || !m_frame->shown())
		{
			dispatch_semaphore_signal(slots);
			return false;
		}

		MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
		MTLRenderPassColorAttachmentDescriptor* color = pass.colorAttachments[0];
		color.texture = drawable.texture;
		color.loadAction = MTLLoadActionClear;
		color.storeAction = MTLStoreActionStore;
		color.clearColor = MTLClearColorMake(0.04, 0.12, 0.24, 1.0);

		id<MTLCommandBuffer> commands = [m_metal->queue commandBuffer];
		id<MTLRenderCommandEncoder> encoder = [commands renderCommandEncoderWithDescriptor:pass];
		if (!encoder)
		{
			dispatch_semaphore_signal(slots);
			rsx_log.error("Metal: could not encode the clear pass");
			return false;
		}
		[encoder endEncoding];

		[commands addCompletedHandler:^(id<MTLCommandBuffer> completed) {
			if (completed.status == MTLCommandBufferStatusError)
				rsx_log.error("Metal: command buffer failed");
			dispatch_semaphore_signal(slots);
		}];
		[commands presentDrawable:drawable];
		[commands commit];
		return true;
	}
}

std::string MTLGSRender::configured_logical_id() const
{
	return rsx::resolve_render_backend_type(g_cfg.video.renderer) == video_renderer::metal ? logical_id() : "";
}
