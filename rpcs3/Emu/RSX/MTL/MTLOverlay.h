#pragma once

#include "Emu/RSX/Overlays/overlay_utils.h"

#include <algorithm>
#include <cmath>
#include <span>

namespace mtl::overlay
{
	constexpr usz max_vertices = 65536;
	constexpr usz max_commands = 256;
	constexpr usz max_image_bytes = 16 * 1024 * 1024;

	constexpr usz vertex_count(usz count, bool quads)
	{
		if (count < 3 || count > max_vertices || (quads && count % 4)) return 0;
		const usz expanded = quads ? count / 4 * 6 : count;
		return expanded <= max_vertices ? expanded : 0;
	}

	struct viewport
	{
		areau area;
		u16 width, height;

		bool valid() const
		{
			return width && height && area.x1 < area.x2 && area.y1 < area.y2 && area.x2 <= 65535 && area.y2 <= 65535;
		}

		areau scissor(areaf clip) const
		{
			if (!valid() || !std::isfinite(clip.x1) || !std::isfinite(clip.x2) || !std::isfinite(clip.y1) || !std::isfinite(clip.y2)) return {};
			if (clip.x1 > clip.x2) clip.flip_horizontal();
			if (clip.y1 > clip.y2) clip.flip_vertical();
			const auto edge = [](float value, u32 extent, u16 scale, bool last)
			{
				const float pixel = std::clamp(value / scale, 0.f, 1.f) * extent;
				return static_cast<u32>(last ? std::floor(pixel + .5f) : std::ceil(pixel - .5f));
			};
			return {area.x1 + edge(clip.x1, area.width(), width, false), area.y1 + edge(clip.y1, area.height(), height, false),
				area.x1 + edge(clip.x2, area.width(), width, true), area.y1 + edge(clip.y2, area.height(), height, true)};
		}

		bool convert(std::span<const vertex> input, bool quads, bool snap, std::span<vertex> output) const
		{
			if (!valid() || output.empty() || vertex_count(input.size(), quads) != output.size()) return false;
			const auto project = [snap](float value, u16 size, u32 extent)
			{
				const float normalized = value / size;
				return snap ? std::floor(normalized * extent + .5f) / extent : normalized;
			};
			constexpr u32 corners[] = {0, 1, 2, 2, 1, 3};
			for (usz index = 0; index < output.size(); ++index)
			{
				auto point = input[quads ? index / 6 * 4 + corners[index % 6] : index];
				point.x() = 2.f * project(point.x(), width, area.width()) - 1.f;
				point.y() = 1.f - 2.f * project(point.y(), height, area.height());
				for (float value : point.values) if (!std::isfinite(value)) return false;
				output[index] = point;
			}
			return true;
		}
	};
}

#ifdef __OBJC__
#import <Metal/Metal.h>

namespace rsx::overlays { class display_manager; }

namespace mtl::overlay
{
	struct renderer
	{
		id<MTLRenderPipelineState> solid = nil, glyphs = nil, image = nil;

		void init(id<MTLDevice> device);
		void encode(rsx::overlays::display_manager& manager, id<MTLCommandBuffer> commands, id<MTLTexture> drawable, areau content) const;
	};
}
#endif
