#pragma once

#include "MTLSurface.h"

#include <cstring>

namespace mtl::transfer
{
	constexpr u32 staging_pitch(const surface_key& key)
	{
		return (key.width * 4u + 255) & ~255u;
	}

	constexpr bool color_surface(const surface_key& key, u32 local_size)
	{
		return key.samples() == 1 && key.valid(local_size) && (key.format() == pixel_format::bgra8 || key.format() == pixel_format::rgba8) &&
			u64{staging_pitch(key)} * key.height <= scanout::max_snapshot_bytes;
	}

	constexpr bool readable(const surface_contents& contents)
	{
		return (contents.defined & RSX_GCM_CLEAR_COLOR_RGBA_MASK) == RSX_GCM_CLEAR_COLOR_RGBA_MASK;
	}

	struct plan
	{
		surface_key source, destination;
		u16 scaled_width, scaled_height;
		u16 clip_x = 0, clip_y = 0, offset_x = 0, offset_y = 0;

		constexpr bool needs_filter(bool interpolate) const
		{
			return interpolate && (scaled_width != source.width || scaled_height != source.height);
		}

		constexpr u32 column(u32 index) const
		{
			return offset_x + ((2 * (index + clip_x) + 1) * source.width) / (2 * scaled_width);
		}

		constexpr u32 row(u32 index) const
		{
			return offset_y + ((2 * (index + clip_y) + 1) * source.height) / (2 * scaled_height);
		}

		constexpr bool valid(u32 local_size) const
		{
			return color_surface(source, local_size) && color_surface(destination, local_size) && destination.color == source.color &&
				scaled_width <= scanout::max_dimension && scaled_height <= scanout::max_dimension &&
				clip_x + destination.width <= scaled_width && clip_y + destination.height <= scaled_height &&
				column(destination.width - 1) < source.width && row(destination.height - 1) < source.height;
		}
	};

	constexpr std::optional<plan> writeback(const surface_key& key, u32 start, u64 end, u32 local_size)
	{
		if (start > key.address || end < key.end() || !key.valid(local_size)) return std::nullopt;
		const auto image = key.expanded();
		if (!color_surface(image, local_size)) return std::nullopt;
		return plan{image, image, image.width, image.height};
	}

	constexpr std::optional<plan> blit(const rsx::blit_src_info& src, const rsx::blit_dst_info& dst, u32 local_size)
	{
		using namespace rsx::blit_engine;
		if (src.dma != CELL_GCM_CONTEXT_DMA_MEMORY_FRAME_BUFFER || dst.dma != CELL_GCM_CONTEXT_DMA_MEMORY_FRAME_BUFFER ||
			src.format != transfer_source_format::a8r8g8b8 || dst.format != transfer_destination_format::a8r8g8b8 ||
			(src.origin != transfer_origin::corner && src.origin != transfer_origin::center) || src.bpp != 4 || dst.bpp != 4 || dst.swizzled ||
			src.width * dst.scale_x != dst.width || src.height * dst.scale_y != dst.height ||
			dst.rsx_address < rsx::constants::local_mem_base ||
			(dst.offset_x + dst.clip_width) * 4u > dst.pitch || dst.offset_y + dst.clip_height > scanout::max_dimension)
			return std::nullopt;

		const u64 start = dst.rsx_address + u64{dst.offset_y} * dst.pitch + dst.offset_x * 4u;
		if (start > 0xffff'ffffu) return std::nullopt;
		constexpr auto color = rsx::surface_color_format::a8r8g8b8;
		const surface_key source{src.rsx_address, src.pitch, src.width, src.height, color};
		const surface_key destination{static_cast<u32>(start), dst.pitch, dst.clip_width, dst.clip_height, color};
		const plan copy{source, destination, dst.width, dst.height, dst.clip_x, dst.clip_y, src.offset_x, src.offset_y};
		if (!copy.valid(local_size) || (start < source.end() && destination.end() > source.address)) return std::nullopt;
		return copy;
	}

	template <typename Access>
	bool copy_rows(const surface_key& key, std::span<u8> packed, Access access)
	{
		if (!color_surface(key, scanout::max_local_bytes) || packed.size() < key.texture_bytes()) return false;
		const u32 bytes = key.width * 4;
		if (key.pitch == bytes) return access(key.address, packed.data(), bytes * key.height);
		for (u32 row = 0; row < key.height; ++row)
			if (!access(key.address + row * key.pitch, packed.data() + row * bytes, bytes)) return false;
		return true;
	}

	template <typename Read>
	bool unchanged(const surface_key& key, std::span<const u8> original, Read read)
	{
		if (!color_surface(key, scanout::max_local_bytes) || original.size() != key.texture_bytes()) return false;
		std::array<u8, scanout::max_dimension * 4> current;
		const u32 bytes = key.width * 4;
		for (u32 row = 0; row < key.height; ++row)
		{
			if (!read(key.address + row * key.pitch, current.data(), bytes) || std::memcmp(current.data(), original.data() + row * bytes, bytes))
				return false;
		}
		return true;
	}

	inline bool pack(const plan& copy, std::span<const u8> staging, std::span<u8> output)
	{
		const auto& src = copy.source;
		const auto& dst = copy.destination;
		const u32 pitch = staging_pitch(src);
		if (!copy.valid(scanout::max_local_bytes) || staging.size() < u64{pitch} * (src.height - 1) + src.width * 4 ||
			output.size() < dst.texture_bytes()) return false;

		using enum rsx::surface_color_format;
		const bool alpha = src.color == a8r8g8b8 || src.color == a8b8g8r8;
		const u8 fixed = src.color == x8r8g8b8_o8r8g8b8 || src.color == x8b8g8r8_o8b8g8r8 ? 255 : 0;
		std::array<u16, scanout::max_dimension> offsets;
		for (u32 column = 0; column < dst.width; ++column) offsets[column] = copy.column(column) * 4;
		for (u32 row = 0; row < dst.height; ++row)
		{
			const auto* input = staging.data() + pitch * copy.row(row);
			for (u32 column = 0; column < dst.width; ++column)
			{
				const auto* pixel = input + offsets[column];
				output[0] = alpha ? pixel[3] : fixed;
				output[1] = pixel[2];
				output[2] = pixel[1];
				output[3] = pixel[0];
				output = output.subspan(4);
			}
		}
		return true;
	}
}
