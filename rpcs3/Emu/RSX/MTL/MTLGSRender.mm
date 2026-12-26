#include "stdafx.h"
#include "MTLGSRender.h"
#include "Emu/RSX/Core/RSXContext.h"
#include "Emu/RSX/Core/RSXDisplayOutput.h"
#include "Emu/RSX/Core/RSXRendererFactory.h"
#include "Emu/RSX/GSFrameBase.h"
#include "Emu/system_config.h"

#import <Metal/Metal.h>
#import <QuartzCore/CAMetalLayer.h>
#import <dispatch/dispatch.h>

#include <cstdio>

namespace
{
	constexpr long frames_in_flight = 3;

	// TODO: Route these printf-style diagnostics through rsx_log.
	void metal_log(const char* message)
	{
		std::fprintf(stderr, "[RSX Metal] %s\n", message);
	}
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
	m_config = {};
	m_config.supports_multidraw = false;
	m_config.supports_hw_instanced_rendering = false;
	m_config.supports_programmable_blending = false;
	m_config.supports_extended_depth_range = false;
	m_config.supports_last_provoking_vertex = false;
	m_config.supports_normalized_barycentrics = false;
	m_config.supports_hw_msaa = false;
	m_config.supports_hw_a2c = false;
	m_config.supports_hw_a2c_1spp = false;
	m_config.supports_hw_a2one = false;
	m_config.supports_framebufferless_rendering = false;
	m_config.supports_hw_renormalization = false;
	m_config.supports_hw_conditional_render = false;
	m_config.supports_passthrough_dma = false;
	m_config.supports_host_gpu_labels = false;
	m_config.supports_asynchronous_compute = false;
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
		metal_log("Expected a CAMetalLayer");
		return false;
	}

	id<MTLDevice> device = MTLCreateSystemDefaultDevice();
	if (!device)
	{
		metal_log("No Metal device available");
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
			metal_log("No prepared Metal layer on the display output");
			return;
		}

		state->queue = [state->device newCommandQueue];
		if (!state->queue || !state->slots)
		{
			metal_log("Failed to initialize the Metal presentation queue");
			return;
		}

		m_metal = std::move(state);
		metal_log("Clear-only presenter ready");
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

std::unique_ptr<rsx::context_resources> MTLGSRender::create_context_resources(rsx::context*)
{
	return std::make_unique<rsx::context_resources>();
}

void MTLGSRender::emit_geometry(u32)
{
	// TODO: Upload RSX textures and track aliased color/depth surfaces per context.
	// TODO: Decompile vertex and fragment programs to MSL 2.4.
	// TODO: Build a pipeline cache keyed by shaders, layout, formats and blend state before encoding draws.
}

bool MTLGSRender::present_frame(const rsx::display_flip_info_t&)
{
	if (!m_metal)
		return false;

	@autoreleasepool
	{
		const CGSize size = m_metal->layer.drawableSize;
		if (size.width < 1 || size.height < 1)
			return false;

		dispatch_semaphore_t slots = m_metal->slots;
		dispatch_semaphore_wait(slots, DISPATCH_TIME_FOREVER);
		id<CAMetalDrawable> drawable = [m_metal->layer nextDrawable];
		if (!drawable)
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
			metal_log("Could not encode the clear pass");
			return false;
		}
		[encoder endEncoding];

		[commands addCompletedHandler:^(id<MTLCommandBuffer> completed) {
			if (completed.status == MTLCommandBufferStatusError)
				metal_log("Metal command buffer failed");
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
