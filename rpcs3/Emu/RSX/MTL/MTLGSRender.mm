#include "stdafx.h"
#include "MTLGSRender.h"
#include "MTLDraw.h"
#include "MTLOverlay.h"
#include "MTLScanout.h"
#include "MTLShader.h"
#include "MTLSurface.h"
#include "MTLTexture.h"
#include "MTLTransfer.h"
#include "Emu/Cell/Modules/cellVideoOut.h"
#include "Emu/Memory/vm.h"
#include "Emu/RSX/Core/RSXRendererFactory.h"
#include "Emu/RSX/Core/RSXReservationLock.hpp"
#include "Emu/RSX/GSFrameBase.h"
#include "Emu/RSX/RSXThread.h"
#include "Emu/system_config.h"
#include "util/asm.hpp"

#include <atomic>
#include <chrono>
#include <cmath>
#include <map>
#include <new>
#include <shared_mutex>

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

	id<MTLComputePipelineState> make_resolve_pipeline(id<MTLDevice> device)
	{
		NSString* source = @R"metal(
#include <metal_stdlib>
using namespace metal;
kernel void expand_samples(texture2d_ms<float, access::read> image [[texture(0)]],
                           texture2d<float, access::write> output [[texture(1)]],
                           uint2 pixel [[thread_position_in_grid]])
{
    if (pixel.x >= output.get_width() || pixel.y >= output.get_height()) return;
    const uint2 grid(2u, image.get_num_samples() / 2u);
    const uint2 location = pixel % grid;
    output.write(image.read(pixel / grid, location.x + 2u * location.y), pixel);
}
)metal";
		NSError* error = nil;
		id<MTLLibrary> library = compile_library(device, source, &error);
		id<MTLFunction> function = [library newFunctionWithName:@"expand_samples"];
		id<MTLComputePipelineState> pipeline = function ? [device newComputePipelineStateWithFunction:function error:&error] : nil;
		if (!pipeline) rsx_log.warning("Metal: MSAA resolve unavailable: %s", error ? error.localizedDescription.UTF8String : "no kernel");
		return pipeline;
	}

	struct guest_function
	{
		id<MTLLibrary> library = nil;
		id<MTLFunction> function = nil;

		explicit operator bool() const { return library && function; }
	};

	struct fragment_unit
	{
		mtl::texture::binding binding{};
		id<MTLTexture> texture = nil;
		id<MTLSamplerState> sampler = nil;
	};

	struct guest_draw
	{
		mtl::pipeline_key key{};
		id<MTLRenderPipelineState> pipeline = nil;
		id<MTLDepthStencilState> depth = nil;
		id<MTLBuffer> vertices = nil, indices = nil, vertex_constants = nil, fragment_constants = nil;
		std::array<fragment_unit, rsx::limits::fragment_textures_count> units{};
		alignas(16) std::array<float, 16> viewport;
		rsx::scissor_state region{};
		MTLPrimitiveType primitive = MTLPrimitiveTypeTriangle;
		u32 count = 0;
		u32 color_required = 0, depth_required = 0;
	};

	id<MTLSamplerState> make_sampler(id<MTLDevice> device, mtl::texture::sampler_key key)
	{
		const auto wrap = [](rsx::texture_wrap_mode mode)
		{
			if (mode == rsx::texture_wrap_mode::wrap) return MTLSamplerAddressModeRepeat;
			if (mode == rsx::texture_wrap_mode::mirror) return MTLSamplerAddressModeMirrorRepeat;
			return MTLSamplerAddressModeClampToEdge;
		};
		MTLSamplerDescriptor* descriptor = [MTLSamplerDescriptor new];
		if (!descriptor) return nil;
		descriptor.normalizedCoordinates = YES;
		descriptor.sAddressMode = wrap(key.wrap_s);
		descriptor.tAddressMode = wrap(key.wrap_t);
		descriptor.rAddressMode = wrap(key.wrap_r);
		descriptor.minFilter = key.min_linear ? MTLSamplerMinMagFilterLinear : MTLSamplerMinMagFilterNearest;
		descriptor.magFilter = key.mag_linear ? MTLSamplerMinMagFilterLinear : MTLSamplerMinMagFilterNearest;
		descriptor.maxAnisotropy = key.anisotropy;
		switch (key.mip)
		{
		case mtl::texture::mip_filter::none: descriptor.mipFilter = MTLSamplerMipFilterNotMipmapped; break;
		case mtl::texture::mip_filter::nearest: descriptor.mipFilter = MTLSamplerMipFilterNearest; break;
		case mtl::texture::mip_filter::linear: descriptor.mipFilter = MTLSamplerMipFilterLinear; break;
		}
		descriptor.lodMinClamp = key.min_lod / 256.f;
		descriptor.lodMaxClamp = key.max_lod / 256.f;
		return [device newSamplerStateWithDescriptor:descriptor];
	}

	id<MTLTexture> make_sampled_texture(id<MTLDevice> device, const mtl::texture::image_key& image, std::span<const u8> source)
	{
		using enum rsx::texture_dimension_extended;
		const auto chain = image.layout();
		std::unique_ptr<u8[]> pixels(new (std::nothrow) u8[chain.decoded_bytes]);
		if (!pixels || !mtl::texture::decode_bgra(image, source, {pixels.get(), chain.decoded_bytes})) return nil;
		MTLTextureDescriptor* descriptor = [MTLTextureDescriptor new];
		if (!descriptor) return nil;
		switch (image.dimension)
		{
		case texture_dimension_2d: descriptor.textureType = MTLTextureType2D; break;
		case texture_dimension_cubemap: descriptor.textureType = MTLTextureTypeCube; break;
		case texture_dimension_3d: descriptor.textureType = MTLTextureType3D; break;
		default: return nil;
		}
		descriptor.pixelFormat = MTLPixelFormatBGRA8Unorm;
		descriptor.width = image.width;
		descriptor.height = image.height;
		descriptor.depth = image.depth;
		descriptor.mipmapLevelCount = image.levels;
		descriptor.storageMode = MTLStorageModeShared;
		descriptor.usage = MTLTextureUsageShaderRead;
		id<MTLTexture> texture = [device newTextureWithDescriptor:descriptor];
		if (!texture) return nil;
		for (u32 face = 0; face < image.faces(); ++face)
		for (u32 index = 0; index < image.levels; ++index)
		{
			const auto level = chain.subresource(face, index);
			[texture replaceRegion:MTLRegionMake3D(0, 0, 0, level.width, level.height, level.depth) mipmapLevel:index slice:face
				withBytes:pixels.get() + level.decoded_offset bytesPerRow:level.upload_row_bytes() bytesPerImage:level.upload_image_bytes()];
		}
		return texture;
	}

	struct render_target
	{
		id<MTLTexture> texture = nil;
		mtl::surface_contents contents{};
		mtl::color_tag tag{};
		std::unique_ptr<u8[]> original{};
		bool original_valid = false;
	};

	bool read_row(u32 address, u8* data, u32 bytes)
	{
		return vm::try_access(address, data, bytes, false);
	}

	bool read_pixel(u32 address, u32& value)
	{
		return vm::try_access(address, &value, sizeof(value), false);
	}

	u32 map_main(const rsx::context& ctx, u32 offset, u64 bytes)
	{
		std::shared_lock lock(ctx.rsxthr->sys_rsx_mtx, std::try_to_lock);
		return lock ? mtl::memory::map_main(offset, bytes, ctx.fw.main_mem_size, ctx.rsxthr->iomap_table, ctx.rsxthr->tiles) : 0;
	}

	template <typename Key>
	bool mapped(const rsx::context& ctx, const Key& key)
	{
		return key.io == mtl::memory::local || (key.address && map_main(ctx, key.io, key.end() - key.address) == key.address);
	}

	template <bool Write = false, typename Key, typename Operation>
	bool access_guest(const rsx::context& ctx, const Key& key, Operation operation)
	{
		if (key.io == mtl::memory::local) return operation();
		std::shared_lock lock(ctx.rsxthr->sys_rsx_mtx, std::try_to_lock);
		const u64 bytes = key.end() - key.address;
		const auto valid = [&]
		{
			return key.address && mtl::memory::map_main(key.io, bytes, ctx.fw.main_mem_size, ctx.rsxthr->iomap_table, ctx.rsxthr->tiles) == key.address;
		};
		if (!lock || !valid()) return false;
		rsx::reservation_lock<Write, 1> reservation(key.address, static_cast<u32>(bytes));
		return valid() && operation() && valid();
	}

	MTLPixelFormat metal_format(mtl::pixel_format format)
	{
		switch (format)
		{
		case mtl::pixel_format::bgra8: return MTLPixelFormatBGRA8Unorm;
		case mtl::pixel_format::rgba8: return MTLPixelFormatRGBA8Unorm;
		case mtl::pixel_format::depth32: return MTLPixelFormatDepth32Float;
		case mtl::pixel_format::depth32_stencil8: return MTLPixelFormatDepth32Float_Stencil8;
		default: return MTLPixelFormatInvalid;
		}
	}

	id<MTLTexture> make_target(id<MTLDevice> device, mtl::pixel_format format, u32 width, u32 height, u32 samples = 1)
	{
		const auto pixel_format = metal_format(format);
		if (pixel_format == MTLPixelFormatInvalid)
			return nil;

		MTLTextureDescriptor* descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:pixel_format
			width:width height:height mipmapped:NO];
		if (!descriptor) return nil;
		if (samples > 1)
		{
			descriptor.textureType = MTLTextureType2DMultisample;
			descriptor.sampleCount = samples;
		}
		descriptor.storageMode = MTLStorageModePrivate;
		descriptor.usage = MTLTextureUsageRenderTarget;
		if (format == mtl::pixel_format::bgra8 || format == mtl::pixel_format::rgba8)
			descriptor.usage |= MTLTextureUsageShaderRead;
		return [device newTextureWithDescriptor:descriptor];
	}

	MTLBlendFactor metal_factor(rsx::blend_factor factor)
	{
		switch (factor)
		{
		case rsx::blend_factor::one: return MTLBlendFactorOne;
		case rsx::blend_factor::src_color: return MTLBlendFactorSourceColor;
		case rsx::blend_factor::one_minus_src_color: return MTLBlendFactorOneMinusSourceColor;
		case rsx::blend_factor::dst_color: return MTLBlendFactorDestinationColor;
		case rsx::blend_factor::one_minus_dst_color: return MTLBlendFactorOneMinusDestinationColor;
		case rsx::blend_factor::src_alpha: return MTLBlendFactorSourceAlpha;
		case rsx::blend_factor::one_minus_src_alpha: return MTLBlendFactorOneMinusSourceAlpha;
		case rsx::blend_factor::dst_alpha: return MTLBlendFactorDestinationAlpha;
		case rsx::blend_factor::one_minus_dst_alpha: return MTLBlendFactorOneMinusDestinationAlpha;
		case rsx::blend_factor::src_alpha_saturate: return MTLBlendFactorSourceAlphaSaturated;
		default: return MTLBlendFactorZero;
		}
	}

	MTLBlendOperation metal_blend_operation(u32 equation)
	{
		switch (equation)
		{
		case CELL_GCM_FUNC_SUBTRACT: return MTLBlendOperationSubtract;
		case CELL_GCM_FUNC_REVERSE_SUBTRACT: return MTLBlendOperationReverseSubtract;
		case CELL_GCM_MIN: return MTLBlendOperationMin;
		case CELL_GCM_MAX: return MTLBlendOperationMax;
		default: return MTLBlendOperationAdd;
		}
	}

	id<MTLRenderPipelineState> make_pipeline(id<MTLDevice> device, const mtl::pipeline_key& key,
		id<MTLFunction> vertex, id<MTLFunction> fragment, NSError** error)
	{
		MTLRenderPipelineDescriptor* descriptor = [MTLRenderPipelineDescriptor new];
		MTLVertexDescriptor* layout = [MTLVertexDescriptor vertexDescriptor];
		if (!descriptor || !layout)
			return nil;
		descriptor.vertexFunction = vertex;
		descriptor.fragmentFunction = fragment;
		descriptor.rasterSampleCount = key.samples;
		constexpr u32 stream = mtl::shader::bindings::vertex_buffer;
		u32 stride = 0;
		for (u32 index = 0; index < 16; ++index)
		{
			if (!(key.vertex_inputs & (1u << index))) continue;
			layout.attributes[index].format = MTLVertexFormatFloat4;
			layout.attributes[index].offset = stride;
			layout.attributes[index].bufferIndex = stream;
			stride += sizeof(mtl::draw::attribute);
		}
		layout.layouts[stream].stride = stride;
		descriptor.vertexDescriptor = layout;
		MTLRenderPipelineColorAttachmentDescriptor* color = descriptor.colorAttachments[0];
		color.pixelFormat = metal_format(key.colors[0]);
		MTLColorWriteMask mask = MTLColorWriteMaskNone;
		if (key.color_mask & RSX_GCM_CLEAR_RED_BIT) mask |= MTLColorWriteMaskRed;
		if (key.color_mask & RSX_GCM_CLEAR_GREEN_BIT) mask |= MTLColorWriteMaskGreen;
		if (key.color_mask & RSX_GCM_CLEAR_BLUE_BIT) mask |= MTLColorWriteMaskBlue;
		if (key.color_mask & RSX_GCM_CLEAR_ALPHA_BIT) mask |= MTLColorWriteMaskAlpha;
		color.writeMask = mask;
		if (key.blend.enabled)
		{
			color.blendingEnabled = YES;
			color.sourceRGBBlendFactor = metal_factor(key.blend.src_rgb);
			color.destinationRGBBlendFactor = metal_factor(key.blend.dst_rgb);
			color.sourceAlphaBlendFactor = metal_factor(key.blend.src_alpha);
			color.destinationAlphaBlendFactor = metal_factor(key.blend.dst_alpha);
			color.rgbBlendOperation = metal_blend_operation(key.blend.rgb_equation);
			color.alphaBlendOperation = metal_blend_operation(key.blend.alpha_equation);
		}
		descriptor.depthAttachmentPixelFormat = metal_format(key.depth);
		if (key.depth == mtl::pixel_format::depth32_stencil8)
			descriptor.stencilAttachmentPixelFormat = descriptor.depthAttachmentPixelFormat;
		return [device newRenderPipelineStateWithDescriptor:descriptor error:error];
	}

	std::optional<MTLCompareFunction> metal_compare(rsx::comparison_function func)
	{
		using enum rsx::comparison_function;
		switch (func)
		{
		case never: return MTLCompareFunctionNever;
		case less: return MTLCompareFunctionLess;
		case equal: return MTLCompareFunctionEqual;
		case less_or_equal: return MTLCompareFunctionLessEqual;
		case greater: return MTLCompareFunctionGreater;
		case not_equal: return MTLCompareFunctionNotEqual;
		case greater_or_equal: return MTLCompareFunctionGreaterEqual;
		case always: return MTLCompareFunctionAlways;
		default: return std::nullopt;
		}
	}

	std::optional<MTLStencilOperation> metal_stencil_op(rsx::stencil_op op)
	{
		using enum rsx::stencil_op;
		switch (op)
		{
		case keep: return MTLStencilOperationKeep;
		case zero: return MTLStencilOperationZero;
		case replace: return MTLStencilOperationReplace;
		case incr: return MTLStencilOperationIncrementClamp;
		case decr: return MTLStencilOperationDecrementClamp;
		case invert: return MTLStencilOperationInvert;
		case incr_wrap: return MTLStencilOperationIncrementWrap;
		case decr_wrap: return MTLStencilOperationDecrementWrap;
		default: return std::nullopt;
		}
	}

	MTLStencilDescriptor* make_stencil_face(const mtl::stencil_face& face)
	{
		const auto compare = metal_compare(face.func);
		const auto fail = metal_stencil_op(face.fail), zfail = metal_stencil_op(face.zfail), zpass = metal_stencil_op(face.zpass);
		MTLStencilDescriptor* descriptor = [MTLStencilDescriptor new];
		if (!descriptor || !compare || !fail || !zfail || !zpass) return nil;
		descriptor.stencilCompareFunction = *compare;
		descriptor.stencilFailureOperation = *fail;
		descriptor.depthFailureOperation = *zfail;
		descriptor.depthStencilPassOperation = *zpass;
		descriptor.readMask = face.read_mask;
		descriptor.writeMask = face.write_mask;
		return descriptor;
	}

	id<MTLDepthStencilState> make_depth_state(id<MTLDevice> device, const mtl::depth_key& key)
	{
		const auto compare = metal_compare(key.compare);
		MTLDepthStencilDescriptor* descriptor = [MTLDepthStencilDescriptor new];
		if (!descriptor || !compare) return nil;
		descriptor.depthWriteEnabled = key.write;
		descriptor.depthCompareFunction = *compare;
		if (key.stencil_test)
		{
			descriptor.frontFaceStencil = make_stencil_face(key.front);
			descriptor.backFaceStencil = make_stencil_face(key.back);
			if (!descriptor.frontFaceStencil || !descriptor.backFaceStencil) return nil;
		}
		return [device newDepthStencilStateWithDescriptor:descriptor];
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
			descriptor.usage = MTLTextureUsageShaderWrite | MTLTextureUsageShaderRead;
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
	mtl::texture::cache<id<MTLTexture>> textures;
	std::map<mtl::texture::sampler_key, id<MTLSamplerState>> samplers;
	mtl::shader::function_cache<guest_function> functions;
	std::optional<guest_draw> pending_draw;
	std::map<mtl::pipeline_key, id<MTLRenderPipelineState>> pipelines;
	std::map<mtl::depth_key, id<MTLDepthStencilState>> depth_states;
	id<MTLComputePipelineState> scanout_pipeline = nil;
	id<MTLComputePipelineState> resolve_pipeline = nil;
	mtl::overlay::renderer overlays;
	std::unique_ptr<u8[]> snapshot;
	u32 capacity = 0;
	std::chrono::steady_clock::time_point next_warning{};
	std::chrono::steady_clock::time_point next_surface_warning{};
	std::map<std::string, std::chrono::steady_clock::time_point> next_draw_warnings;
	std::string last_present_log;

	bool skip_draw(const char* reason)
	{
		// Throttle per reason: one global timer hid every distinct cause
		// behind whichever skip happened to log first.
		const auto now = std::chrono::steady_clock::now();
		auto& next = next_draw_warnings[reason ? reason : ""];
		if (now >= next)
		{
			rsx_log.warning("Metal: skipping guest draw: %s", reason);
			next = now + std::chrono::seconds(5);
			if (next_draw_warnings.size() > 64) next_draw_warnings.clear();
		}
		return false;
	}

	bool reserve_snapshot(u32 bytes)
	{
		if (capacity < bytes)
		{
			snapshot.reset(new (std::nothrow) u8[bytes]);
			capacity = snapshot ? bytes : 0;
		}
		return snapshot != nullptr;
	}

	bool read_snapshot(u32 address, u32 bytes)
	{
		return reserve_snapshot(bytes) && vm::try_access(address, snapshot.get(), bytes, false);
	}

	bool read_stream(mtl::draw::stream stream)
	{
		return stream.bytes && !surfaces.overlaps(stream.address, stream.bytes) && read_snapshot(stream.address, stream.bytes);
	}

	u16 upload_textures(const rsx::context& ctx, guest_draw& draw, u16 required)
	{
		const auto upload = [&](const mtl::texture::image_key& image, std::span<const u8> source)
		{
			id<MTLTexture> texture = make_sampled_texture(device, image, source);
			return std::pair{texture, texture.allocatedSize};
		};
		usz source_budget = mtl::texture::max_bytes, decoded_budget = mtl::texture::max_bytes;
		u16 ready = 0;
		for (u32 index = 0; index < draw.units.size(); ++index)
		{
			if (!(required & (1u << index))) continue;
			auto& unit = draw.units[index];
			const auto& image = unit.binding.image;
			const auto& key = unit.binding.sampler;
			const u32 bytes = static_cast<u32>(image.source_bytes());
			if (bytes > source_budget || image.decoded_bytes() > decoded_budget || !reserve_snapshot(bytes) ||
				!access_guest(ctx, image, [&] { return read_stream({image.address, bytes}); })) break;
			source_budget -= bytes;
			decoded_budget -= image.decoded_bytes();
			auto sampler = samplers.find(key);
			if (sampler == samplers.end())
			{
				id<MTLSamplerState> state = make_sampler(device, key);
				if (!state) break;
				if (samplers.size() >= 128) samplers.erase(samplers.begin());
				sampler = samplers.emplace(key, state).first;
			}
			unit.sampler = sampler->second;
			unit.texture = mtl::texture::get_or_upload(textures, image, {snapshot.get(), bytes}, upload);
			if (!unit.texture) break;
			ready |= 1u << index;
		}
		return ready;
	}

	bool upload_geometry(const rsx::context& ctx, mtl::draw::range vertices, guest_draw& draw)
	{
		using namespace mtl::draw;
		const auto& regs = *ctx.register_state;
		const auto& clause = regs.current_draw_clause;
		const u32 local_size = ctx.rsxthr->local_mem_size;
		const bool indexed = clause.command == rsx::draw_command::indexed;
		const u16 mask = draw.key.vertex_inputs;
		if ((mask & ~regs.vertex_attrib_input_mask()) || (mask & regs.frequency_divider_operation_mask()))
			return skip_draw("disabled or frequency-modified vertex inputs");

		if (clause.primitive == rsx::primitive_type::triangle_strip)
			draw.primitive = MTLPrimitiveTypeTriangleStrip;
		if (indexed || clause.primitive == rsx::primitive_type::triangle_fan || clause.primitive == rsx::primitive_type::quads)
		{
			u32 index_size = 0;
			std::span<const u8> source;
			if (indexed)
			{
				if (regs.index_array_location() != CELL_GCM_LOCATION_LOCAL || regs.restart_index_enabled_raw())
					return skip_draw("non-local indices or primitive restart");
				switch (regs.index_type())
				{
				case rsx::index_array_type::u16: index_size = 2; break;
				case rsx::index_array_type::u32: index_size = 4; break;
				default: return skip_draw("invalid index type");
				}
				const auto indices = local_stream(local_size, regs.index_array_address(), vertices, index_size, index_size);
				if (indices.address % index_size || !read_stream(indices))
					return skip_draw("unaligned, aliased or unreadable index array");
				source = {snapshot.get(), indices.bytes};
			}
			draw.indices = [device newBufferWithLength:draw.count * sizeof(u32) options:MTLResourceStorageModeShared];
			if (!draw.indices.contents)
				return skip_draw("index allocation failed");
			vertices = make_indices(clause.primitive, vertices, source, index_size, regs.vertex_data_base_index(),
				{static_cast<u32*>(draw.indices.contents), draw.count});
			if (!vertices.count)
				return skip_draw("invalid or oversized index span");
		}

		const u32 inputs = std::popcount(mask);
		const u32 attributes = inputs * vertices.count;
		draw.vertices = [device newBufferWithLength:attributes * sizeof(attribute) options:MTLResourceStorageModeShared];
		if (!draw.vertices.contents)
			return skip_draw("vertex allocation failed");
		std::span output{static_cast<attribute*>(draw.vertices.contents), attributes};
		u32 remaining = max_fetch_bytes, slot = 0;
		for (u32 index = 0; index < regs.vertex_arrays_info.size(); ++index)
		{
			if (!(mask & (1u << index))) continue;
			const auto& info = regs.vertex_arrays_info[index];
			if ((info.offset() >> 31) != CELL_GCM_LOCATION_LOCAL || info.frequency() > 1 || !info.size())
				return skip_draw("non-local, divided or missing vertex array");
			const u32 offset = rsx::get_vertex_offset_from_base(regs.vertex_data_base_offset(), info.offset());
			const auto stream = local_stream(local_size, offset, vertices, info.stride(), vertex_size(info.type(), info.size()));
			if (stream.bytes > remaining || !read_stream(stream) ||
				!unpack_stream(info.type(), info.size(), info.stride(), {snapshot.get(), stream.bytes}, output, inputs, slot++))
				return skip_draw("invalid, oversized, aliased or unreadable vertex array");
			remaining -= stream.bytes;
		}
		return true;
	}

	bool upload_constants(id<MTLBuffer> __strong& buffer, mtl::shader::stage type, const mtl::shader::bindings& layout,
		std::span<const std::byte> source)
	{
		const auto& offsets = layout.constant_offsets;
		if (offsets.empty()) return true;
		// Indexed VP constants wrap at 512; entries past the 468 uploaded stay zero.
		buffer = [device newBufferWithLength:(layout.indexed_constants ? 512 : offsets.size()) * 16 options:MTLResourceStorageModeShared];
		return buffer.contents && mtl::shader::pack_constants(type, offsets, source, {static_cast<u32*>(buffer.contents), offsets.size() * 4});
	}

	// Games often draw into a surface they never cleared through RSX (blit-filled
	// or reused display buffer). Surfaces were only created by clear(), so every
	// such draw was skipped and the frame stayed black. Initialize only the
	// aspects the draw actually needs, at submission time (end_draw), so a
	// speculative prepare that later skips leaves no black authoritative
	// surface behind. Color contents are uploaded from guest memory (preserving
	// blit-filled backgrounds) and snapshotted as the writeback baseline.
	render_target* ensure_attachment(const rsx::context& ctx, const mtl::surface_key& key, u32 required)
	{
		if (!key.address || !required)
			return nullptr;
		const bool is_color = key.color != rsx::surface_color_format{};
		auto* target = surfaces.find(key);
		if (target && !(required & ~target->contents.defined))
			return target;
		if (!target)
		{
			id<MTLTexture> texture = make_target(device, key.format(), key.width, key.height, key.samples());
			if (!texture)
				return nullptr;
			render_target fresh{texture};
			usz bytes = std::max<usz>(texture.allocatedSize, key.texture_bytes());
			if (is_color && mtl::transfer::color_surface(key.expanded(), mtl::scanout::max_local_bytes))
			{
				fresh.original.reset(new (std::nothrow) u8[key.texture_bytes()]);
				if (fresh.original) bytes += key.texture_bytes();
			}
			target = surfaces.insert(key, std::move(fresh), bytes);
			if (!target)
				return nullptr;
		}
		const u32 missing = required & ~target->contents.defined;
		if (!missing)
			return target;

		if (is_color)
		{
			// Alpha-only gap on an otherwise defined surface: declare it
			// opaque instead of clear-wiping the defined RGB.
			if (missing == RSX_GCM_CLEAR_ALPHA_BIT && (target->contents.defined & RSX_GCM_CLEAR_COLOR_RGB_MASK) == RSX_GCM_CLEAR_COLOR_RGB_MASK)
			{
				target->contents.defined |= RSX_GCM_CLEAR_ALPHA_BIT;
				target->contents.uniform |= RSX_GCM_CLEAR_ALPHA_BIT;
				target->contents.rgba[3] = 255;
				return target;
			}
			std::optional<mtl::color_tag> sample;
			if (!access_guest(ctx, key, [&]
			{
				sample = mtl::sample_color(key.address, key.expanded(), read_pixel);
				return sample.has_value();
			}))
				return nullptr;
			// Baseline first: without it writeback/blit/CPU-read all break,
			// and a main-memory surface must not be ensured at all.
			if (!target->original && mtl::transfer::color_surface(key.expanded(), mtl::scanout::max_local_bytes))
				target->original.reset(new (std::nothrow) u8[key.texture_bytes()]);
			if (target->original)
				target->original_valid = access_guest(ctx, key, [&]
				{
					return mtl::transfer::copy_rows(key.expanded(), {target->original.get(), key.texture_bytes()}, read_row);
				});
			if (key.io != mtl::memory::local && !target->original_valid)
			{
				surfaces.invalidate(key.address, key.end());
				return nullptr;
			}
			bool uploaded = false;
			if (target->original_valid && key.samples() == 1)
			{
				const u32 pitch = mtl::transfer::staging_pitch(key);
				id<MTLBuffer> staging = [device newBufferWithLength:u64{pitch} * key.height options:MTLResourceStorageModeShared];
				if (staging.contents)
				{
					auto* out = static_cast<u8*>(staging.contents);
					for (u32 row = 0; row < key.height; ++row)
					{
						const u8* in = target->original.get() + usz{row} * key.width * 4;
						u8* dst = out + usz{row} * pitch;
						for (u32 column = 0; column < key.width; ++column, in += 4, dst += 4)
						{
							dst[0] = in[3]; dst[1] = in[2]; dst[2] = in[1]; dst[3] = in[0];
						}
					}
					id<MTLCommandBuffer> commands = [queue commandBuffer];
					id<MTLBlitCommandEncoder> blit = commands ? [commands blitCommandEncoder] : nil;
					if (blit)
					{
						[blit copyFromBuffer:staging sourceOffset:0 sourceBytesPerRow:pitch sourceBytesPerImage:0
							sourceSize:MTLSizeMake(key.width, key.height, 1) toTexture:target->texture
							destinationSlice:0 destinationLevel:0 destinationOrigin:MTLOriginMake(0, 0, 0)];
						[blit endEncoding];
						[commands commit];
						uploaded = true;
					}
				}
			}
			if (!uploaded)
			{
				MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
				if (!pass)
					return nullptr;
				MTLRenderPassColorAttachmentDescriptor* color = pass.colorAttachments[0];
				color.texture = target->texture;
				color.loadAction = MTLLoadActionClear;
				color.storeAction = MTLStoreActionStore;
				color.clearColor = MTLClearColorMake(0, 0, 0, 1);
				id<MTLCommandBuffer> commands = [queue commandBuffer];
				id<MTLRenderCommandEncoder> encoder = commands ? [commands renderCommandEncoderWithDescriptor:pass] : nil;
				if (!encoder)
					return nullptr;
				[encoder endEncoding];
				[commands commit];
				target->contents.uniform = RSX_GCM_CLEAR_COLOR_RGBA_MASK;
				target->contents.rgba = {0, 0, 0, 255};
			}
			else
			{
				target->contents.uniform &= ~RSX_GCM_CLEAR_COLOR_RGBA_MASK;
			}
			target->contents.defined |= RSX_GCM_CLEAR_COLOR_RGBA_MASK;
			target->tag = *sample;
			rsx_log.notice("Metal: initialized uncleared color attachment 0x%x (%s)", key.address, uploaded ? "guest upload" : "clear");
			return target;
		}

		// Depth/stencil: clear only the missing aspect, load the defined one.
		MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
		if (!pass)
			return nullptr;
		pass.depthAttachment.texture = target->texture;
		pass.depthAttachment.loadAction = (missing & RSX_GCM_CLEAR_DEPTH_BIT) ? MTLLoadActionClear
			: (target->contents.defined & RSX_GCM_CLEAR_DEPTH_BIT) ? MTLLoadActionLoad : MTLLoadActionDontCare;
		pass.depthAttachment.storeAction = MTLStoreActionStore;
		pass.depthAttachment.clearDepth = 1.0;
		if (target->texture.pixelFormat == MTLPixelFormatDepth32Float_Stencil8)
		{
			pass.stencilAttachment.texture = target->texture;
			pass.stencilAttachment.loadAction = (missing & RSX_GCM_CLEAR_STENCIL_BIT) ? MTLLoadActionClear
				: (target->contents.defined & RSX_GCM_CLEAR_STENCIL_BIT) ? MTLLoadActionLoad : MTLLoadActionDontCare;
			pass.stencilAttachment.storeAction = MTLStoreActionStore;
			pass.stencilAttachment.clearStencil = 0;
		}
		id<MTLCommandBuffer> commands = [queue commandBuffer];
		id<MTLRenderCommandEncoder> encoder = commands ? [commands renderCommandEncoderWithDescriptor:pass] : nil;
		if (!encoder)
			return nullptr;
		[encoder endEncoding];
		[commands commit];
		if (missing & RSX_GCM_CLEAR_DEPTH_BIT)
		{
			target->contents.defined |= RSX_GCM_CLEAR_DEPTH_BIT;
			target->contents.uniform |= RSX_GCM_CLEAR_DEPTH_BIT;
			target->contents.depth = 1.f;
		}
		if ((missing & RSX_GCM_CLEAR_STENCIL_BIT) && target->texture.pixelFormat == MTLPixelFormatDepth32Float_Stencil8)
		{
			target->contents.defined |= RSX_GCM_CLEAR_STENCIL_BIT;
			target->contents.uniform |= RSX_GCM_CLEAR_STENCIL_BIT;
			target->contents.stencil = 0;
		}
		rsx_log.notice("Metal: initialized uncleared depth attachment 0x%x", key.address);
		return target;
	}

	bool prepare_draw(const rsx::context& ctx, guest_draw& draw)
	{
		using namespace mtl::shader;
		const auto& regs = *ctx.register_state;
		auto& clause = ctx.register_state->current_draw_clause;
		if ((clause.command != rsx::draw_command::array && clause.command != rsx::draw_command::indexed) || clause.empty() ||
			clause.is_immediate_draw || clause.is_trivial_instanced_draw || clause.pass_count() != 1 || !clause.inline_vertex_array.empty() ||
			ctx.draw_processor.get_push_buffer_index_count() || ctx.draw_processor.get_push_buffer_vertex_count())
			return skip_draw("requires one non-immediate array range");
		clause.begin();
		const auto range = clause.get_range();
		const bool single = clause.is_single_draw();
		draw.count = mtl::draw::element_count(clause.primitive, range.count);
		if (clause.next() || !single || !draw.count)
			return skip_draw("unsupported primitive, range or restart barrier");

		const auto& layout = ctx.fb.layout;
		if (layout.target != rsx::surface_target::surface_a)
			return skip_draw("MRT or surface-B-only target not supported");
		const auto keys = mtl::draw::framebuffer_keys(layout, regs);
		// Validate only the attachments actually used (color A + zeta); an
		// unsupported B/C/D entry must not poison an otherwise valid draw.
		if (ctx.fb.current_context != rsx::context_draw || !bound[0].address ||
			bound[0] != keys[0] || bound.back() != keys.back() || !mapped(ctx, bound[0]) || (ctx.graphics_state & (rsx::rtt_config_dirty | rsx::scissor_config_state_dirty)) ||
			regs.surface_clip_width() != layout.width || regs.surface_clip_height() != layout.height || regs.surface_clip_origin_x() || regs.surface_clip_origin_y() ||
			regs.window_offset_x() || regs.window_offset_y() || regs.window_clip_type() ||
			regs.window_clip_horizontal() < layout.width || regs.window_clip_vertical() < layout.height)
			return skip_draw("unsupported framebuffer or clip window");
		draw.region = mtl::clear_region(layout, ctx.draw_state.scissor);
		ctx.draw_processor.fill_scale_offset_data(draw.viewport.data(), true);
		if (!draw.region.x2 || !draw.region.y2 || !std::all_of(draw.viewport.begin(), draw.viewport.end(), [](float value) { return std::isfinite(value); }))
			return skip_draw("empty region or invalid viewport");
		auto targets = mtl::prepare_targets(bound);
		if (!targets || !mtl::draw::configure_state(regs, *targets, g_cfg.video.shader_precision != gpu_preset_level::low))
			return skip_draw("unsupported raster, depth/stencil, alpha or blend state");
		draw.key = *targets;
		// Do not initialize attachments here: prepare is speculative and a
		// later skip must not leave a black surface claiming authority over
		// guest contents. Record what end_draw must ensure at submission.
		const auto& tests = draw.key.depth_stencil;
		draw.color_required = RSX_GCM_CLEAR_COLOR_RGB_MASK | draw.key.color_mask;
		draw.depth_required = (tests.depth_test ? RSX_GCM_CLEAR_DEPTH_BIT : 0) | (tests.stencil_test ? RSX_GCM_CLEAR_STENCIL_BIT : 0);
		if (draw.depth_required && !bound.back().address)
			return skip_draw("depth/stencil test without zeta surface");

		const u32 start = regs.transform_program_start();
		if (start >= regs.transform_program.size() / 4)
			return skip_draw("invalid VP entry point");

		const auto [offset, location] = regs.shader_program_address();
		const u32 local_size = ctx.rsxthr->local_mem_size;
		if (location != CELL_GCM_LOCATION_LOCAL || offset % 16 || local_size > mtl::scanout::max_local_bytes || offset >= local_size)
			return skip_draw("invalid or non-local FP address");
		const u32 bytes = std::min(fragment_bytes, local_size - offset) & ~15u;
		const u32 address = rsx::constants::local_mem_base + offset;
		std::array<u32, fragment_bytes / sizeof(u32)> fragment_words;
		if (!bytes || surfaces.overlaps(address, bytes) || !vm::try_access(address, fragment_words.data(), bytes, false))
			return skip_draw("aliased or unreadable FP");
		const auto words = std::span(fragment_words).first(bytes / sizeof(u32));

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
		state fp{stage::fragment, 0, regs.shader_control() & (CELL_GCM_SHADER_CONTROL_32_BITS_EXPORTS |
			CELL_GCM_SHADER_CONTROL_DEPTH_EXPORT | RSX_SHADER_CONTROL_USES_KIL), regs.texcoord_control_mask()};
		fp.alpha = draw.key.depth_stencil.alpha;
		const u32 aniso_override = g_cfg.video.strict_rendering_mode ? 0 : g_cfg.video.anisotropic_level_override.get();
		for (u32 index = 0; index < draw.units.size(); ++index)
		{
			if (const auto binding = mtl::texture::describe(regs, index, local_size, aniso_override,
				[&](u32 io, u64 size) { return map_main(ctx, io, size); }))
			{
				draw.units[index].binding = *binding;
				fp.textures[index] = binding->image.dimension;
			}
		}
		const auto& vertex = functions.get({vp, std::span(regs.transform_program).subspan(start * 4)}, compile);
		if (!vertex.resource) return skip_draw(vertex.error.c_str());
		const auto& fragment = functions.get({fp, words}, compile);
		if (!fragment.resource) return skip_draw(fragment.error.c_str());
		const u16 uploaded = upload_textures(ctx, draw, fragment.layout.texture_samplers);
		if (!mtl::bind_shaders(draw.key, vertex, fragment, uploaded)) return skip_draw("missing texture, sampler, attribute or unmatched stage inputs");

		auto pipeline = pipelines.find(draw.key);
		if (pipeline == pipelines.end())
		{
			NSError* error = nil;
			id<MTLRenderPipelineState> state = make_pipeline(device, draw.key, vertex.resource.function, fragment.resource.function, &error);
			if (!state)
				// Never negative-cache nil: retry next draw instead of
				// skipping this pipeline key forever.
				return skip_draw(error.localizedDescription.UTF8String ? error.localizedDescription.UTF8String : "render pipeline unavailable");
			if (pipelines.size() >= 128) pipelines.erase(pipelines.begin());
			pipeline = pipelines.emplace(draw.key, state).first;
		}
		draw.pipeline = pipeline->second;
		if (!draw.pipeline) return skip_draw("render pipeline unavailable");
		if (draw.depth_required)
		{
			auto state = depth_states.find(draw.key.depth_stencil);
			if (state == depth_states.end())
			{
				id<MTLDepthStencilState> resource = make_depth_state(device, draw.key.depth_stencil);
				if (!resource) return skip_draw("depth/stencil state unavailable");
				if (depth_states.size() >= 128) depth_states.erase(depth_states.begin());
				state = depth_states.emplace(draw.key.depth_stencil, resource).first;
			}
			draw.depth = state->second;
		}
		if (!upload_constants(draw.vertex_constants, stage::vertex, vertex.layout, std::as_bytes(std::span(regs.transform_constants))) ||
			!upload_constants(draw.fragment_constants, stage::fragment, fragment.layout, std::as_bytes(words)))
			return skip_draw("constant upload failed");
		return upload_geometry(ctx, {range.first, range.count}, draw);
	}

	void invalidate(u32 start, u64 end)
	{
		surfaces.invalidate(start, end);
		textures.invalidate(start, end);
	}

	void apply_invalidations(const MTLGSRender& owner)
	{
		const auto invalidated = owner.m_invalidated.exchange({});
		if (command_failed.exchange(false))
		{
			surfaces = {};
			textures = {};
		}
		else if (invalidated.valid())
			invalidate(invalidated.start, u64{invalidated.end} + 1);
	}

	void drain()
	{
		for (const auto& slot : slots)
		{
			dispatch_semaphore_wait(slot.ready, DISPATCH_TIME_FOREVER);
			dispatch_semaphore_signal(slot.ready);
		}
	}

	id<MTLTexture> resolve_color(id<MTLCommandBuffer> commands, id<MTLTexture> source)
	{
		const usz samples = source.sampleCount;
		if (samples == 1) return source;
		if (!resolve_pipeline || (samples != 2 && samples != 4)) return nil;
		const usz width = source.width * 2, height = source.height * (samples / 2);
		if (width * height * 4 > mtl::scanout::max_snapshot_bytes) return nil;
		MTLTextureDescriptor* descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:source.pixelFormat
			width:width height:height mipmapped:NO];
		if (!descriptor) return nil;
		descriptor.storageMode = MTLStorageModePrivate;
		descriptor.usage = MTLTextureUsageShaderWrite | MTLTextureUsageShaderRead;
		id<MTLTexture> output = [device newTextureWithDescriptor:descriptor];
		if (!output) return nil;
		id<MTLComputeCommandEncoder> encoder = [commands computeCommandEncoder];
		if (!encoder) return nil;
		[encoder setComputePipelineState:resolve_pipeline];
		[encoder setTexture:source atIndex:0];
		[encoder setTexture:output atIndex:1];
		[encoder dispatchThreadgroups:MTLSizeMake((width + 7) / 8, (height + 7) / 8, 1) threadsPerThreadgroup:MTLSizeMake(8, 8, 1)];
		[encoder endEncoding];
		return output;
	}

	bool transfer(const MTLGSRender& owner, const mtl::transfer::plan& copy, const render_target& target)
	{
		const auto& src = copy.source;
		const auto& dst = copy.destination;
		if (!target.original_valid || !target.texture || !mtl::transfer::readable(target.contents) || command_failed.load() ||
			owner.m_invalidated.load().valid() || !reserve_snapshot(dst.texture_bytes())) return false;

		const u32 pitch = mtl::transfer::staging_pitch(src);
		id<MTLBuffer> staging = [device newBufferWithLength:pitch * src.height options:MTLResourceStorageModeShared];
		if (!staging.contents) return false;
		id<MTLCommandBuffer> commands = [queue commandBuffer];
		id<MTLTexture> source = resolve_color(commands, target.texture);
		if (!source || source.width != src.width || source.height != src.height) return false;
		id<MTLBlitCommandEncoder> encoder = [commands blitCommandEncoder];
		if (!encoder) return false;
		[encoder copyFromTexture:source sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0)
			sourceSize:MTLSizeMake(src.width, src.height, 1) toBuffer:staging destinationOffset:0
			destinationBytesPerRow:pitch destinationBytesPerImage:0];
		[encoder endEncoding];
		[commands commit];
		[commands waitUntilCompleted];
		if (commands.status != MTLCommandBufferStatusCompleted)
		{
			command_failed.store(true);
			return false;
		}

		const std::span<u8> packed{snapshot.get(), dst.texture_bytes()};
		if (!mtl::transfer::pack(copy, {static_cast<const u8*>(staging.contents), staging.length}, packed)) return false;
		return access_guest<true>(*owner.m_ctx, dst, [&]
		{
			if (!mtl::transfer::unchanged(src, {target.original.get(), src.texture_bytes()}, read_row) ||
				!vm::check_addr(dst.address, vm::page_writable, static_cast<u32>(dst.end() - dst.address))) return false;
			return mtl::transfer::copy_rows(dst, packed, [&](u32 address, u8* data, u32 bytes)
			{
				return !owner.m_invalidated.load().valid() && vm::try_access(address, data, bytes, true);
			});
		});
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
			state.apply_invalidations(owner);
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
					rsx_log.error("Metal: command buffer failed: %s",
						completed.error.localizedDescription.UTF8String ? completed.error.localizedDescription.UTF8String : "unknown");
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
			rsx_log.warning("Metal: skipping guest surface operation: %s", reason);
			next_surface_warning = now + std::chrono::seconds(5);
		}
	}

	bool encode_clear(const rsx::context& ctx, id<MTLCommandBuffer> commands, const rsx::clear_state& clear, const rsx::scissor_state& region, bool full)
	{
		const u32 width = region.x2 - region.x1, height = region.y2 - region.y1;
		MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
		if (!pass) return false;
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
				std::optional<mtl::color_tag> sample;
				if (!access_guest(ctx, key, [&]
				{
					sample = mtl::sample_color(key.address, key.expanded(), read_pixel);
					return sample.has_value();
				}))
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
				texture = make_target(device, key.format(), key.width, key.height, key.samples());
			usz bytes = std::max<usz>(texture.allocatedSize, key.texture_bytes());
			if (target && target->original) bytes += key.texture_bytes();
			if (!texture || bytes > remaining)
			{
				surfaces.invalidate(key.address, key.end());
				warn_surface("texture allocation failed or exceeds cache budget");
				continue;
			}
			if (!target)
			{
				render_target fresh{texture};
				if (key.texture_bytes() <= remaining - bytes && mtl::transfer::color_surface(key.expanded(), mtl::scanout::max_local_bytes))
				{
					fresh.original.reset(new (std::nothrow) u8[key.texture_bytes()]);
					if (fresh.original) bytes += key.texture_bytes();
				}
				target = surfaces.insert(key, std::move(fresh), bytes);
			}
			if (target->original && full && (!target->contents.defined || (plan->mask & RSX_GCM_CLEAR_COLOR_RGBA_MASK) == RSX_GCM_CLEAR_COLOR_RGBA_MASK))
				target->original_valid = access_guest(ctx, key, [&]
				{
					return mtl::transfer::copy_rows(key.expanded(), {target->original.get(), key.texture_bytes()}, read_row);
				});
			if (key.io != mtl::memory::local && !target->original_valid)
			{
				surfaces.invalidate(key.address, key.end());
				warn_surface("main-memory surface needs a complete baseline");
				continue;
			}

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
		region = g_cfg.video.stretch_to_display_area ? areau{0, 0, output.width, output.height}
			: rsx::apply_render_position(display.aspect_convert_region({image.width, image.height}, output), output);
		if (region.x1 >= region.x2 || region.y1 >= region.y2 || region.x2 > output.width || region.y2 > output.height)
			return "invalid display region";

		const u32 address = rsx::get_address(ctx, buffer.offset, CELL_GCM_LOCATION_LOCAL, image.bytes);
		if (!address)
			return "unmapped local address";

		// Prefer an exact layout match, but fall back to any defined color
		// surface at the display address and scale it: pitch/dimension
		// mismatch alone must not drop to a never-written-back guest
		// snapshot (black or stale frame).
		mtl::surface_key matched{};
		auto* surface = surfaces.find_if([&](const auto& key)
		{
			if (key.matches(address, image)) { matched = key; return true; }
			return false;
		});
		if (!surface)
			surface = surfaces.find_if([&](const auto& key)
			{
				if (key.io == mtl::memory::local && key.address == address && key.color != rsx::surface_color_format{} &&
					((key.format() == mtl::pixel_format::bgra8 && image.color == mtl::scanout::format::xrgb) ||
					 (key.format() == mtl::pixel_format::rgba8 && image.color == mtl::scanout::format::xbgr)))
				{
					matched = key;
					return true;
				}
				return false;
			});
		if (surface && (surface->contents.defined & RSX_GCM_CLEAR_COLOR_RGB_MASK) == RSX_GCM_CLEAR_COLOR_RGB_MASK)
		{
			const bool same_layout = matched.columns() == image.width && matched.rows() == image.height && matched.pitch == image.pitch;
			if (same_layout && mtl::sample_color(address, image, read_pixel) != surface->tag)
			{
				surfaces.invalidate(address, u64{address} + image.bytes);
			}
			else
			{
				id<MTLTexture> resolved = resolve_color(commands, surface->texture);
				if (!resolved) return "could not resolve guest samples";
				if (surface->contents.direct_blit(image, region.width(), region.height()) &&
					resolved.width >= region.width() && resolved.height >= region.height())
				{
					source = resolved;
					return nullptr;
				}
				id<MTLComputeCommandEncoder> fit = scanout_pipeline && slot.resize(device, region.width(), region.height()) ? [commands computeCommandEncoder] : nil;
				if (fit)
				{
					[fit setComputePipelineState:scanout_pipeline];
					[fit setTexture:resolved atIndex:0];
					[fit setTexture:slot.texture atIndex:1];
					[fit dispatchThreadgroups:MTLSizeMake((region.width() + 7) / 8, (region.height() + 7) / 8, 1)
						threadsPerThreadgroup:MTLSizeMake(8, 8, 1)];
					[fit endEncoding];
					source = slot.texture;
					return nullptr;
				}
				if (surface->texture.sampleCount > 1) return "could not convert resolved samples";
				// No fit pipeline: direct blit crop beats a stale guest snapshot.
				if (resolved.width >= region.width() && resolved.height >= region.height() &&
					resolved.pixelFormat == MTLPixelFormatBGRA8Unorm)
				{
					source = resolved;
					return nullptr;
				}
			}
		}

		if (surfaces.any([&](const auto& key) { return key.samples() > 1 && key.address < u64{address} + image.bytes && address < key.end(); }))
			return "display does not match expanded MSAA surface";
		if (!image.can_snapshot())
			return "guest snapshot exceeds size limit";
		if (!read_snapshot(address, image.bytes))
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
	m_config.resolves_own_programs = true;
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
		state->resolve_pipeline = make_resolve_pipeline(state->device);
		if (g_cfg.misc.use_native_interface) state->overlays.init(state->device);
		m_metal = std::move(state);
		rsx_log.notice("Metal: Guest clears, limited draws, mip sampling, color transfers and scanout ready");
	}
}

void MTLGSRender::on_shutdown()
{
	if (!m_metal)
		return;

	m_metal->drain();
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
		m_metal->textures = {};
		m_metal->pending_draw.reset();
	}
}

bool MTLGSRender::is_framebuffer_bound() const
{
	return m_metal && std::any_of(m_metal->bound.begin(), m_metal->bound.end(), [](const auto& key) { return key.address != 0; });
}

bool MTLGSRender::on_framebuffer_bound(const rsx::framebuffer_layout& layout)
{
	if (!m_metal || !m_ctx || !m_ctx->rsxthr || !m_ctx->register_state)
		return false;

	const auto keys = mtl::draw::framebuffer_keys(layout, *m_ctx->register_state);
	m_metal->pending_draw.reset();
	m_metal->bound = {};
	for (usz index = 0; index < keys.size(); ++index)
	{
		const auto& key = keys[index];
		auto& info = index == keys.size() - 1 ? m_ctx->fb.depth_surface_info : m_ctx->fb.surface_info[index];
		info = {};
		if (!key.address)
			continue;

		if (!mtl::can_bind(layout, keys, index, m_ctx->rsxthr->local_mem_size) || !mapped(*m_ctx, key) ||
			(key.samples() > 1 && (!m_metal->resolve_pipeline || ![m_metal->device supportsTextureSampleCount:key.samples()] ||
				(key.color != rsx::surface_color_format{} && key.texture_bytes() > mtl::scanout::max_snapshot_bytes))))
		{
			const u64 span = u64{key.pitch} * key.height * layout.aa_factors[1];
			m_metal->invalidate(key.address, key.address + std::max<u64>(span, 1));
			m_metal->warn_surface("unsupported layout, alias or guest memory range");
			continue;
		}

		m_metal->surfaces.invalidate(key.address, key.end(), &key);
		m_metal->textures.invalidate(key.address, key.end());
		m_metal->bound[index] = key;
		info.address = key.address;
		info.pitch = key.pitch;
		info.width = key.width;
		info.height = key.height;
		info.color_format = key.color;
		info.depth_format = key.depth;
		info.bpp = key.guest_bpp();
		info.samples = static_cast<u8>(key.samples());
		info.range = utils::address_range32::start_length(key.address, static_cast<u32>(key.end() - key.address));
	}
	return is_framebuffer_bound();
}

void MTLGSRender::begin_draw()
{
	if (m_metal)
		m_metal->pending_draw.emplace();
}

bool MTLGSRender::can_draw() const
{
	if (!m_metal || !m_metal->pending_draw || !m_ctx || !m_ctx->rsxthr || !m_ctx->register_state || !m_ctx->in_begin_end ||
		!m_ctx->graphics_state.test(rsx::rtt_config_valid) || !m_frame || !m_frame->shown())
		return false;
	@autoreleasepool
	{
		auto& pending = m_metal->pending_draw;
		m_metal->apply_invalidations(*this);
		if (!pending->pipeline && !m_metal->prepare_draw(*m_ctx, *pending))
			pending.reset();
		return pending.has_value();
	}
}

void MTLGSRender::on_invalidate_memory_range(rsx::context* ctx, const utils::address_range32& range, rsx::invalidation_cause cause)
{
	if (!range.valid()) return;
	if (cause == rsx::invalidation_cause::read && ctx && ctx->rsxthr && ctx->rsxthr->is_current_thread())
	{
		if (ctx != m_ctx || !m_metal) return;
		m_metal->drain();
		m_metal->apply_invalidations(*this);
		const u64 end = u64{range.end} + 1;
		m_metal->surfaces.for_each([&](const auto& key, const render_target& target)
		{
			const auto copy = mtl::transfer::writeback(key, range.start, end, ctx->rsxthr->local_mem_size);
			if (!copy) return;
			@autoreleasepool
			{
				if (m_metal->transfer(*this, *copy, target))
					rsx_log.trace("Metal: wrote back color surface 0x%x", key.address);
				else
					m_metal->warn_surface("color writeback unavailable, changed or incomplete");
			}
		});
		m_metal->invalidate(range.start, end);
		return;
	}
	m_invalidated.atomic_op([&](utils::address_range32& pending) { pending.set_min_max(range); });
}

void MTLGSRender::write_barrier(u32 address, u32 length)
{
	if (m_metal && length)
		m_metal->invalidate(address, u64{address} + length);
}

bool MTLGSRender::scaled_image_from_memory(const rsx::blit_src_info& src, const rsx::blit_dst_info& dst, bool interpolate)
{
	if (!m_metal) return false;
	bool handled = false;
	@autoreleasepool
	{
		const auto copy = mtl::transfer::blit(src, dst, m_ctx && m_ctx->rsxthr ? m_ctx->rsxthr->local_mem_size : 0);
		const auto matches = [&](const mtl::surface_key& key) { return key.expanded() == copy->source; };
		if (copy && m_metal->surfaces.find_if(matches))
		{
			m_metal->drain();
			m_metal->apply_invalidations(*this);
			const auto& output = copy->destination;
			const auto* target = m_metal->surfaces.find_if(matches);
			if (target && (!m_metal->surfaces.overlaps(output.address, static_cast<u32>(output.end() - output.address)) ||
				m_metal->surfaces.find(output)))
			{
				const auto& input = copy->source;
				const bool fallback = copy->needs_filter(interpolate);
				const auto operation = fallback ? mtl::transfer::plan{input, input, input.width, input.height} : *copy;
				if (!m_metal->transfer(*this, operation, *target))
				{
					m_metal->surfaces.invalidate(input.address, input.end());
					m_metal->warn_surface("blit source changed or transfer failed");
				}
				else if (fallback)
				{
					m_metal->invalidate(input.address, input.end());
					rsx_log.trace("Metal: wrote back blit source 0x%x for CPU filtering", input.address);
				}
				else
				{
					handled = true;
					rsx_log.trace("Metal: guest blit 0x%x -> 0x%x (%ux%u)", input.address, output.address, output.width, output.height);
				}
			}
		}
		m_metal->surfaces.invalidate_blit(dst);
		m_metal->textures.invalidate_blit(dst);
	}
	return handled;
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
		if (commands && m_frame && m_frame->shown() && m_metal->encode_clear(*m_ctx, commands, m_ctx->draw_state.clear, region, full) &&
			m_frame->shown() && !m_invalidated.load().valid() && !m_metal->command_failed.load() &&
			std::all_of(m_metal->bound.begin(), m_metal->bound.end(), [&](const auto& key) { return mapped(*m_ctx, key); }))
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

bool MTLGSRender::end_draw()
{
	if (!m_metal || !m_metal->pending_draw || !m_metal->pending_draw->pipeline)
		return false;
	@autoreleasepool
	{
		const auto draw = std::move(*m_metal->pending_draw);
		m_metal->pending_draw.reset();
		metal_state::submission work(*this);
		const auto& bound = m_metal->bound;
		if (!m_frame || !m_frame->shown() || !bound[0].address)
			return m_metal->skip_draw("inactive frame or changed attachments");
		// Guest contents changed behind our back (blit/CPU fill): drop the
		// stale surface and re-initialize from guest instead of skipping
		// every later draw on a tag mismatch.
		if (auto* existing = m_metal->surfaces.find(bound[0]);
			existing && (existing->contents.defined & RSX_GCM_CLEAR_COLOR_RGB_MASK) &&
			!access_guest(*m_ctx, bound[0], [&] { return mtl::sample_color(bound[0].address, bound[0].expanded(), read_pixel) == existing->tag; }))
			m_metal->surfaces.invalidate(bound[0].address, bound[0].end());
		auto* color = m_metal->ensure_attachment(*m_ctx, bound[0], draw.color_required);
		auto* depth = draw.depth_required ? m_metal->ensure_attachment(*m_ctx, bound.back(), draw.depth_required) : nullptr;
		if (!color || (draw.depth_required && !depth) ||
			!mtl::draw::can_load(draw.key, color->contents, depth ? &depth->contents : nullptr))
			return m_metal->skip_draw("attachments could not be initialized");
		for (const auto& unit : draw.units)
		{
			if (!unit.texture) continue;
			const auto* current = m_metal->textures.find(unit.binding.image);
			if (!current || current->texture != unit.texture)
				return m_metal->skip_draw("texture invalidated before submission");
		}

		id<MTLCommandBuffer> commands = [m_metal->queue commandBuffer];
		MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
		if (!commands || !pass) return m_metal->skip_draw("render pass unavailable");
		pass.colorAttachments[0].texture = color->texture;
		pass.colorAttachments[0].loadAction = MTLLoadActionLoad;
		pass.colorAttachments[0].storeAction = MTLStoreActionStore;
		if (depth)
		{
			pass.depthAttachment.texture = depth->texture;
			pass.depthAttachment.loadAction = (depth->contents.defined & RSX_GCM_CLEAR_DEPTH_BIT) ? MTLLoadActionLoad : MTLLoadActionDontCare;
			pass.depthAttachment.storeAction = MTLStoreActionStore;
			if (draw.key.depth == mtl::pixel_format::depth32_stencil8)
			{
				pass.stencilAttachment.texture = depth->texture;
				pass.stencilAttachment.loadAction = (depth->contents.defined & RSX_GCM_CLEAR_STENCIL_BIT) ? MTLLoadActionLoad : MTLLoadActionDontCare;
				pass.stencilAttachment.storeAction = MTLStoreActionStore;
			}
		}

		id<MTLRenderCommandEncoder> encoder = [commands renderCommandEncoderWithDescriptor:pass];
		if (!encoder) return m_metal->skip_draw("render encoder unavailable");
		[encoder setRenderPipelineState:draw.pipeline];
		if (draw.depth) [encoder setDepthStencilState:draw.depth];
		const auto& tests = draw.key.depth_stencil;
		if (tests.stencil_test) [encoder setStencilFrontReferenceValue:tests.front.ref backReferenceValue:tests.back.ref];
		[encoder setFrontFacingWinding:draw.key.winding == rsx::front_face::cw ? MTLWindingClockwise : MTLWindingCounterClockwise];
		if (draw.key.cull != rsx::cull_face{})
			[encoder setCullMode:draw.key.cull == rsx::cull_face::front ? MTLCullModeFront : MTLCullModeBack];
		const MTLViewport viewport{0., 0., static_cast<double>(bound[0].width), static_cast<double>(bound[0].height), 0., 1.};
		const auto& region = draw.region;
		const MTLScissorRect scissor{region.x1, region.y1, usz{region.x2} - region.x1, usz{region.y2} - region.y1};
		[encoder setViewport:viewport];
		[encoder setScissorRect:scissor];
		using mtl::shader::bindings;
		[encoder setVertexBuffer:draw.vertices offset:0 atIndex:bindings::vertex_buffer];
		[encoder setVertexBytes:draw.viewport.data() length:sizeof(draw.viewport) atIndex:bindings::viewport_buffer];
		if (draw.vertex_constants) [encoder setVertexBuffer:draw.vertex_constants offset:0 atIndex:bindings::constant_buffer];
		if (draw.fragment_constants) [encoder setFragmentBuffer:draw.fragment_constants offset:0 atIndex:bindings::constant_buffer];
		std::array<mtl::texture::channel_map, rsx::limits::fragment_textures_count> remaps{};
		bool textured = false;
		for (u32 index = 0; index < draw.units.size(); ++index)
		{
			const auto& unit = draw.units[index];
			if (!unit.texture) continue;
			textured = true;
			remaps[index] = unit.binding.remap;
			[encoder setFragmentTexture:unit.texture atIndex:index];
			[encoder setFragmentSamplerState:unit.sampler atIndex:index];
		}
		if (textured) [encoder setFragmentBytes:remaps.data() length:sizeof(remaps) atIndex:bindings::fragment_remap_buffer];
		if (draw.indices)
			[encoder drawIndexedPrimitives:draw.primitive indexCount:draw.count indexType:MTLIndexTypeUInt32 indexBuffer:draw.indices indexBufferOffset:0];
		else
			[encoder drawPrimitives:draw.primitive vertexStart:0 vertexCount:draw.count];
		[encoder endEncoding];
		if (!m_frame->shown() || !mapped(*m_ctx, bound[0]) ||
			std::any_of(draw.units.begin(), draw.units.end(), [&](const auto& unit) { return unit.texture && !mapped(*m_ctx, unit.binding.image); }) ||
			m_invalidated.load().valid() || m_metal->command_failed.load())
			return m_metal->skip_draw("frame or memory invalidated during encoding");
		work.commit(commands);
		mtl::draw::mark_written(draw.key, color->contents, depth ? &depth->contents : nullptr);
		rsx_log.trace("Metal: submitted guest draw VP=%llu FP=%llu elements=%u indexed=%d", draw.key.vertex_shader, draw.key.fragment_shader, draw.count, draw.indices != nil);
		return true;
	}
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

		// Overlay (loading logo) must letterbox like the game image, never stretch to the
		// full 4:3 drawable when scanout failed before a region was computed.
		areau overlay_region = region;
		if (!overlay_region.width() || !overlay_region.height())
		{
			rsx::avconf display;
			const size2u output{static_cast<u32>(drawable.texture.width), static_cast<u32>(drawable.texture.height)};
			overlay_region = rsx::apply_render_position(display.aspect_convert_region({1280, 720}, output), output);
		}
		{
			const std::string present_log = fmt::format("Metal: present drawable=%ux%u region=%u,%u-%ux%u failure=%s",
				drawable.texture.width, drawable.texture.height, overlay_region.x1, overlay_region.y1,
				overlay_region.width(), overlay_region.height(), failure ? failure : "none");
			if (present_log != m_metal->last_present_log)
			{
				m_metal->last_present_log = present_log;
				rsx_log.notice("%s", present_log);
			}
		}
		if (m_ctx && m_ctx->rsxthr && m_ctx->rsxthr->overlay_manager())
			m_metal->overlays.encode(*m_ctx->rsxthr->overlay_manager(), commands, drawable.texture, overlay_region);
		if (!m_frame->shown()) return false;
		[commands presentDrawable:drawable];
		work.commit(commands);
		return true;
	}
}

std::string MTLGSRender::configured_logical_id() const
{
	return rsx::resolve_render_backend_type(g_cfg.video.renderer) == video_renderer::metal ? logical_id() : "";
}
