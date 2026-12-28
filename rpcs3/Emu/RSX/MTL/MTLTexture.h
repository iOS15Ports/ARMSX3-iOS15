#pragma once

#include "MTLSurface.h"
#include "Emu/RSX/rsx_methods.h"
#include "3rdparty/bcdec/bcdec.hpp"

#include <bit>
#include <cstring>
#include <memory>
#include <new>

namespace mtl::texture
{
	constexpr u32 max_bytes = 32 * 1024 * 1024;

	struct image_key
	{
		u32 address, pitch;
		u16 width, height;
		u8 format;
		bool swizzled;

		bool operator==(const image_key&) const = default;

		constexpr u32 block_bytes() const
		{
			switch (format)
			{
			case CELL_GCM_TEXTURE_A8R8G8B8: return 4;
			case CELL_GCM_TEXTURE_COMPRESSED_DXT1: return 8;
			case CELL_GCM_TEXTURE_COMPRESSED_DXT23:
			case CELL_GCM_TEXTURE_COMPRESSED_DXT45: return 16;
			default: return 0;
			}
		}

		constexpr u32 columns() const { return block_bytes() == 4 ? width : (width + 3u) / 4; }
		constexpr u32 rows() const { return block_bytes() == 4 ? height : (height + 3u) / 4; }
		constexpr u32 row_bytes() const { return columns() * block_bytes(); }
		constexpr u64 source_bytes() const { return height ? u64{pitch} * (rows() - 1) + row_bytes() : 0; }
		constexpr u64 end() const { return address + source_bytes(); }
		constexpr usz decoded_bytes() const { return usz{width} * height * 4; }

		constexpr bool valid(u32 local_size) const
		{
			if (!block_bytes() || !width || !height || width > scanout::max_dimension || height > scanout::max_dimension ||
				address % block_bytes() || pitch % block_bytes() || pitch < row_bytes() || pitch > scanout::max_dimension * 4 ||
				address < rsx::constants::local_mem_base || local_size > scanout::max_local_bytes ||
				end() > u64{rsx::constants::local_mem_base} + local_size || source_bytes() > max_bytes || decoded_bytes() > max_bytes)
				return false;
			return !swizzled || (pitch == row_bytes() && (block_bytes() != 4 || (std::has_single_bit(width) && std::has_single_bit(height))));
		}
	};

	struct sampler_key
	{
		rsx::texture_wrap_mode wrap_s, wrap_t;
		bool min_linear, mag_linear;

		auto operator<=>(const sampler_key&) const = default;
	};

	constexpr std::optional<sampler_key> decode_sampler(u32 address, u32 filter)
	{
		using enum rsx::texture_wrap_mode;
		const auto wrap_mode = [](u32 value)
		{
			const auto mode = static_cast<rsx::texture_wrap_mode>(value & 15);
			return mode == clamp ? clamp_to_edge : mode;
		};
		const auto wrap_s = wrap_mode(address);
		const auto wrap_t = wrap_mode(address >> 8);
		for (const auto mode : {wrap_s, wrap_t})
			if (mode != wrap && mode != mirror && mode != clamp_to_edge) return std::nullopt;

		const u32 min_filter = (filter >> 16) & 7;
		const u32 mag_filter = (filter >> 24) & 7;
		if (min_filter < CELL_GCM_TEXTURE_NEAREST || min_filter > CELL_GCM_TEXTURE_LINEAR_LINEAR ||
			(mag_filter != CELL_GCM_TEXTURE_NEAREST && mag_filter != CELL_GCM_TEXTURE_LINEAR))
			return std::nullopt;
		const bool linear = min_filter == CELL_GCM_TEXTURE_LINEAR || min_filter == CELL_GCM_TEXTURE_LINEAR_NEAREST ||
			min_filter == CELL_GCM_TEXTURE_LINEAR_LINEAR;
		return sampler_key{wrap_s, wrap_t, linear, mag_filter == CELL_GCM_TEXTURE_LINEAR};
	}

	struct binding
	{
		image_key image;
		sampler_key sampler;
	};

	inline std::optional<binding> describe(const rsx::rsx_state& regs, u32 unit, u32 local_size)
	{
		if (unit >= regs.fragment_textures.size()) return std::nullopt;
		const auto& raw = regs.registers;
		const u32 base = unit * 8;
		const u32 control = raw[NV4097_SET_TEXTURE_CONTROL0 + base];
		const u32 format = raw[NV4097_SET_TEXTURE_FORMAT + base];
		const u32 address = raw[NV4097_SET_TEXTURE_ADDRESS + base];
		const u32 filter = raw[NV4097_SET_TEXTURE_FILTER + base];
		const u32 offset = raw[NV4097_SET_TEXTURE_OFFSET + base] & 0x7fff'ffff;
		constexpr u32 local_2d = (CELL_GCM_LOCATION_LOCAL + 1) | (CELL_GCM_TEXTURE_BORDER_COLOR << 3) | (CELL_GCM_TEXTURE_DIMENSION_2 << 4);
		constexpr u32 alpha_kill_aniso_min_lod = (1u << 2) | (7u << 4) | (0xfffu << 19);
		constexpr u32 aniso_bias_remap_gamma = (15u << 4) | (15u << 12) | (0xffu << 20);
		constexpr u32 lod_bias_signed = 0x1fff | (15u << 28);
		if (!(control >> 31) || (control & alpha_kill_aniso_min_lod) || (format & 0xff) != local_2d || (format >> 16) != 1 ||
			(address & aniso_bias_remap_gamma) || (filter & lod_bias_signed) || raw[NV4097_SET_TEXTURE_CONTROL1 + base] != RSX_TEXTURE_REMAP_IDENTITY ||
			local_size > scanout::max_local_bytes || offset >= local_size)
			return std::nullopt;

		const auto sampler = decode_sampler(address, filter);
		const u32 rect = raw[NV4097_SET_TEXTURE_IMAGE_RECT + base];
		const u8 type = static_cast<u8>(format >> 8);
		image_key image{rsx::constants::local_mem_base + offset, raw[NV4097_SET_TEXTURE_CONTROL3 + unit] & 0xfffff,
			static_cast<u16>(rect >> 16), static_cast<u16>(rect), static_cast<u8>(type & ~CELL_GCM_TEXTURE_LN), !(type & CELL_GCM_TEXTURE_LN)};
		if (image.swizzled) image.pitch = image.row_bytes();
		if (!sampler || !image.valid(local_size)) return std::nullopt;
		return binding{image, *sampler};
	}

	inline bool decode_bgra(const image_key& image, std::span<const u8> source, std::span<u8> output)
	{
		if (!image.valid(scanout::max_local_bytes) || source.size() < image.source_bytes() || output.size() < image.decoded_bytes())
			return false;

		if (image.format == CELL_GCM_TEXTURE_A8R8G8B8)
		{
			const u32 side = std::min(image.width, image.height);
			const u32 interleaved = side * side - 1;
			const u32 column_mask = 0x5555'5555u | ~interleaved;
			const u32 row_mask = 0xaaaa'aaaau | ~interleaved;
			u32 row_offset = 0;
			for (u32 row = 0; row < image.height; ++row)
			{
				u32 column_offset = 0;
				for (u32 column = 0; column < image.width; ++column)
				{
					const u32 offset = image.swizzled ? (row_offset | column_offset) * 4 : row * image.pitch + column * 4;
					for (u32 channel = 0; channel < 4; ++channel) output[channel] = source[offset + 3 - channel];
					output = output.subspan(4);
					column_offset = (column_offset - column_mask) & column_mask;
				}
				row_offset = (row_offset - row_mask) & row_mask;
			}
			return true;
		}

		const auto unpack = image.format == CELL_GCM_TEXTURE_COMPRESSED_DXT1 ? bcdec_bc1 :
			image.format == CELL_GCM_TEXTURE_COMPRESSED_DXT23 ? bcdec_bc2 : bcdec_bc3;
		for (u32 row = 0; row < image.rows(); ++row)
		{
			for (u32 column = 0; column < image.columns(); ++column)
			{
				alignas(u64) u8 block[16];
				u32 pixels[16];
				std::memcpy(block, source.data() + row * image.pitch + column * image.block_bytes(), image.block_bytes());
				unpack(block, reinterpret_cast<u8*>(pixels), 16);
				const u32 count = std::min(4u, image.width - column * 4);
				for (u32 line = 0; line < 4 && row * 4 + line < image.height; ++line)
				{
					const u32 index = (row * 4 + line) * image.width + column * 4;
					std::memcpy(output.data() + index * 4, pixels + line * 4, count * 4);
				}
			}
		}
		return true;
	}

	template <typename Resource>
	struct cached_image
	{
		Resource texture;
		std::unique_ptr<u8[]> source;
	};

	template <typename Resource>
	using cache = image_cache<image_key, cached_image<Resource>>;

	template <typename Resource, typename Upload>
	Resource get_or_upload(cache<Resource>& images, const image_key& key, std::span<const u8> source, Upload upload)
	{
		if (!key.valid(scanout::max_local_bytes) || source.size() != key.source_bytes()) return {};
		if (const auto* hit = images.find(key))
		{
			if (!std::memcmp(source.data(), hit->source.get(), source.size())) return hit->texture;
			images.invalidate(key.address, key.end());
		}
		std::unique_ptr<u8[]> copy(new (std::nothrow) u8[source.size()]);
		if (!copy) return {};
		std::memcpy(copy.get(), source.data(), source.size());
		const auto [texture, allocated] = upload(key, source);
		const usz bytes = std::max<usz>(allocated, key.decoded_bytes());
		if (!texture || bytes > images.byte_limit - source.size()) return {};
		const auto* stored = images.insert(key, {texture, std::move(copy)}, bytes + source.size());
		return stored ? stored->texture : Resource{};
	}
}
