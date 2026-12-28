#include "stdafx.h"
#include "MTLOverlay.h"
#include "Emu/Cell/timers.hpp"
#include "Emu/RSX/Overlays/overlay_manager.h"

#include <map>

namespace mtl::overlay
{
	void renderer::init(id<MTLDevice> device)
	{
		NSString* source = @R"metal(
#include <metal_stdlib>
using namespace metal;
struct Point { float4 position [[position]]; float2 uv; };
vertex Point overlay_vertex(const device float4* points [[buffer(0)]], uint index [[vertex_id]])
{
    const float4 point = points[index];
    return Point{float4(point.xy, 0.f, 1.f), point.zw};
}
fragment float4 overlay_solid(constant float4& tint [[buffer(0)]]) { return tint; }
fragment float4 overlay_font(Point point [[stage_in]], constant float4& tint [[buffer(0)]], texture2d_array<float> atlas [[texture(0)]])
{
    constexpr sampler filtering(address::clamp_to_edge, filter::linear);
    const float layer = floor(point.uv.y);
    if (layer < 0.f || layer >= float(atlas.get_array_size())) return float4(0.f);
    return tint * atlas.sample(filtering, float2(point.uv.x, fract(point.uv.y)), uint(layer), level(0.f)).r;
}
fragment float4 overlay_image(Point point [[stage_in]], constant float4& tint [[buffer(0)]], texture2d<float> image [[texture(0)]])
{
    constexpr sampler filtering(address::clamp_to_edge, filter::linear);
    return tint * image.sample(filtering, point.uv);
}
)metal";
		MTLCompileOptions* options = [MTLCompileOptions new];
		options.languageVersion = MTLLanguageVersion2_4;
		NSError* error = nil;
		id<MTLLibrary> library = [device newLibraryWithSource:source options:options error:&error];
		MTLRenderPipelineDescriptor* descriptor = [MTLRenderPipelineDescriptor new];
		descriptor.vertexFunction = [library newFunctionWithName:@"overlay_vertex"];
		MTLRenderPipelineColorAttachmentDescriptor* color = descriptor.colorAttachments[0];
		color.pixelFormat = MTLPixelFormatBGRA8Unorm;
		color.writeMask = MTLColorWriteMaskRed | MTLColorWriteMaskGreen | MTLColorWriteMaskBlue;
		color.blendingEnabled = YES;
		color.sourceRGBBlendFactor = MTLBlendFactorSourceAlpha;
		color.destinationRGBBlendFactor = MTLBlendFactorOneMinusSourceAlpha;
		const auto pipeline = [&](NSString* name) -> id<MTLRenderPipelineState>
		{
			descriptor.fragmentFunction = [library newFunctionWithName:name];
			if (!descriptor.vertexFunction || !descriptor.fragmentFunction) return nil;
			return [device newRenderPipelineStateWithDescriptor:descriptor error:&error];
		};
		solid = pipeline(@"overlay_solid");
		glyphs = pipeline(@"overlay_font");
		image = pipeline(@"overlay_image");
		if (!solid || !glyphs || !image) rsx_log.warning("Metal: overlay pipeline unavailable: %s", error ? error.localizedDescription.UTF8String : "missing function");
	}

	struct uploads
	{
		usz remaining = max_image_bytes;
		std::map<const rsx::overlays::font*, id<MTLTexture>> fonts;

		id<MTLTexture> texture(id<MTLDevice> device, const rsx::overlays::compiled_resource::command_config& config)
		{
			using namespace rsx::overlays;
			const bool glyph = config.texture_ref == image_resource_id::font_file;
			const auto* font = config.font_ref;
			const auto* raw = static_cast<const image_info_base*>(config.external_data_ref);
			size3u size{};
			if (glyph)
			{
				if (!font) return nil;
				size = font->get_glyph_data_dimensions();
				if (const auto found = fonts.find(font); found != fonts.end() && found->second.arrayLength == size.depth) return found->second;
			}
			else
			{
				if (!raw || raw->w <= 0 || raw->h <= 0 || raw->w > 2048 || raw->h > 2048 || raw->channels != 4 || !raw->get_data()) return nil;
				size = {static_cast<u32>(raw->w), static_cast<u32>(raw->h), 1};
			}
			const usz pitch = size.width * (glyph ? 1u : 4u), plane = pitch * size.height;
			const usz bytes = plane * size.depth;
			if (!bytes || bytes > remaining) return nil;
			const auto data = glyph ? std::span<const u8>(font->get_glyph_data()) : raw->as_span();
			if (!data.data() || data.size() != bytes) return nil;
			MTLTextureDescriptor* descriptor = [MTLTextureDescriptor new];
			if (!descriptor) return nil;
			descriptor.textureType = glyph ? MTLTextureType2DArray : MTLTextureType2D;
			descriptor.pixelFormat = glyph ? MTLPixelFormatR8Unorm : MTLPixelFormatRGBA8Unorm;
			descriptor.width = size.width;
			descriptor.height = size.height;
			descriptor.arrayLength = size.depth;
			descriptor.storageMode = MTLStorageModeShared;
			descriptor.usage = MTLTextureUsageShaderRead;
			id<MTLTexture> result = [device newTextureWithDescriptor:descriptor];
			if (!result) return nil;
			remaining -= bytes;
			for (u32 layer = 0; layer < size.depth; ++layer)
				[result replaceRegion:MTLRegionMake3D(0, 0, 0, size.width, size.height, 1) mipmapLevel:0 slice:layer
					withBytes:data.data() + plane * layer bytesPerRow:pitch bytesPerImage:0];
			if (glyph) fonts[font] = result;
			return result;
		}
	};

	void renderer::encode(rsx::overlays::display_manager& manager, id<MTLCommandBuffer> commands, id<MTLTexture> drawable, areau content) const
	{
		using namespace rsx::overlays;
		if (drawable.pixelFormat != MTLPixelFormatBGRA8Unorm || drawable.width > 65535 || drawable.height > 65535) return;
		const areau window{0, 0, static_cast<u32>(drawable.width), static_cast<u32>(drawable.height)};
		std::vector<u32> retired;
		{
			std::lock_guard lock(manager);
			for (const auto& view : manager.get_dirty()) retired.push_back(view->uid);
			id<MTLRenderCommandEncoder> encoder = nil;
			uploads resources;
			usz vertices = max_vertices, batches = max_commands;
			for (const auto& view : manager.get_views())
			{
				const auto area = view->use_window_space || !content.width() || !content.height() ? window : content;
				view->set_render_viewport(static_cast<u16>(area.width()), static_cast<u16>(area.height()));
				const viewport screen{area, view->get_virtual_width(), view->get_virtual_height()};
				for (const auto& batch : view->get_compiled().draw_commands)
				{
					if (!batches || !vertices || !screen.valid()) break;
					--batches;
					const auto& config = batch.config;
					const bool quads = config.primitives == primitive_type::quad_list;
					if ((!quads && config.primitives != primitive_type::triangle_strip) || config.blur_strength || config.sdf_config.func != sdf_function::none) continue;
					const usz count = vertex_count(batch.verts.size(), quads);
					const auto clip = config.clip_region ? screen.scissor(config.clip_rect) : area;
					if (!count || count > vertices || clip.x1 >= clip.x2 || clip.y1 >= clip.y2) continue;
					id<MTLRenderPipelineState> state = nil;
					switch (config.texture_ref)
					{
					case image_resource_id::none: state = solid; break;
					case image_resource_id::font_file: state = glyphs; break;
					case image_resource_id::raw_image: state = image; break;
					default: continue;
					}
					if (!state) continue;
					id<MTLTexture> texture = nil;
					if (config.texture_ref != image_resource_id::none)
					{
						texture = resources.texture(drawable.device, config);
						if (!texture) continue;
					}
					static_assert(sizeof(vertex) == 16);
					vertices -= count;
					id<MTLBuffer> buffer = [drawable.device newBufferWithLength:count * sizeof(vertex) options:MTLResourceStorageModeShared];
					if (!buffer.contents || !screen.convert(batch.verts, quads, !config.disable_vertex_snap, {static_cast<vertex*>(buffer.contents), count})) continue;
					if (!encoder)
					{
						MTLRenderPassDescriptor* pass = [MTLRenderPassDescriptor renderPassDescriptor];
						if (!pass) break;
						pass.colorAttachments[0].texture = drawable;
						pass.colorAttachments[0].loadAction = MTLLoadActionLoad;
						pass.colorAttachments[0].storeAction = MTLStoreActionStore;
						encoder = [commands renderCommandEncoderWithDescriptor:pass];
						if (!encoder) break;
					}
					auto tint = config.color;
					if (config.pulse_glow) tint.a *= (std::sin(config.get_sinus_value()) + 1.f) * .5f;
					const MTLViewport bounds{double(area.x1), double(area.y1), double(area.width()), double(area.height()), 0., 1.};
					const MTLScissorRect scissor{clip.x1, clip.y1, clip.width(), clip.height()};
					[encoder setViewport:bounds];
					[encoder setScissorRect:scissor];
					[encoder setRenderPipelineState:state];
					[encoder setVertexBuffer:buffer offset:0 atIndex:0];
					[encoder setFragmentBytes:tint.rgba length:sizeof(tint.rgba) atIndex:0];
					if (texture) [encoder setFragmentTexture:texture atIndex:0];
					[encoder drawPrimitives:quads ? MTLPrimitiveTypeTriangle : MTLPrimitiveTypeTriangleStrip vertexStart:0 vertexCount:count];
				}
				view->update(get_system_time());
			}
			[encoder endEncoding];
		}
		if (!retired.empty()) manager.dispose(retired);
	}
}
