#pragma once

#include "MTLSurface.h"
#include "Emu/RSX/Utils/color_utils.hpp"
#include "Emu/RSX/rsx_methods.h"
#include "3rdparty/bcdec/bcdec.hpp"
#include "util/asm.hpp"

#include <bit>
#include <cstring>
#include <memory>
#include <new>

namespace mtl::texture
{
	using enum rsx::texture_dimension_extended;

	constexpr u32 max_bytes = 32 * 1024 * 1024;
	constexpr u32 max_levels = std::bit_width(scanout::max_dimension);
	constexpr u32 max_volume_dimension = 2048;

	struct format_block
	{
		u32 width = 1, height = 1, bytes = 0;
	};

	struct mip_chain
	{
		struct level
		{
			u16 width, height, depth;
			u32 pitch;
			u64 source_offset, decoded_offset;

			constexpr u32 upload_row_bytes() const { return width * 4u; }
			constexpr u32 upload_image_bytes() const { return depth > 1 ? upload_row_bytes() * height : 0; }
		};

		std::array<level, max_levels> levels{};
		u64 source_face_stride = 0, decoded_face_stride = 0;
		u64 source_bytes = 0, decoded_bytes = 0;

		constexpr level subresource(u32 face, u32 index) const
		{
			auto result = levels[index];
			result.source_offset += face * source_face_stride;
			result.decoded_offset += face * decoded_face_stride;
			return result;
		}
	};

	struct image_key
	{
		u32 address, pitch;
		u16 width, height;
		u8 format;
		bool swizzled;
		u16 levels = 1;
		rsx::texture_dimension_extended dimension = texture_dimension_2d;
		u16 depth = 1;
		u32 io = memory::local;

		bool operator==(const image_key&) const = default;

		constexpr format_block block() const
		{
			switch (format)
			{
			case CELL_GCM_TEXTURE_B8: return {1, 1, 1};
			case CELL_GCM_TEXTURE_G8B8:
			case CELL_GCM_TEXTURE_A1R5G5B5:
			case CELL_GCM_TEXTURE_D1R5G5B5:
			case CELL_GCM_TEXTURE_A4R4G4B4:
			case CELL_GCM_TEXTURE_R5G5B5A1:
			case CELL_GCM_TEXTURE_R5G6B5:
			case CELL_GCM_TEXTURE_R6G5B5: return {1, 1, 2};
			case CELL_GCM_TEXTURE_D8R8G8B8:
			case CELL_GCM_TEXTURE_A8R8G8B8: return {1, 1, 4};
			case CELL_GCM_TEXTURE_COMPRESSED_B8R8_G8R8:
			case CELL_GCM_TEXTURE_COMPRESSED_R8B8_R8G8: return {2, 1, 4};
			case CELL_GCM_TEXTURE_COMPRESSED_DXT1: return {4, 4, 8};
			case CELL_GCM_TEXTURE_COMPRESSED_DXT23:
			case CELL_GCM_TEXTURE_COMPRESSED_DXT45: return {4, 4, 16};
			default: return {};
			}
		}

		constexpr u32 columns() const { return (width + block().width - 1) / block().width; }
		constexpr u32 rows() const { return (height + block().height - 1) / block().height; }
		constexpr u32 row_bytes() const { return columns() * block().bytes; }
		constexpr u32 faces() const { return dimension == texture_dimension_cubemap ? 6 : 1; }

		constexpr u16 level_limit() const
		{
			const u32 side = block().height == 4 ? std::max(1, std::min(width, height) / 4) : std::max(width, height);
			return std::bit_width(side);
		}

		constexpr mip_chain layout() const
		{
			mip_chain chain;
			if (!block().bytes || !width || !height || !depth || !levels || levels > max_levels || levels > level_limit() ||
				pitch < row_bytes() || pitch > scanout::max_dimension * 4) return chain;
			auto level = *this;
			for (u32 index = 0; index < levels; ++index)
			{
				chain.levels[index] = {level.width, level.height, level.depth, level.pitch, chain.source_face_stride, chain.decoded_face_stride};
				chain.source_face_stride += u64{level.pitch} * level.rows() * level.depth;
				chain.decoded_face_stride += u64{level.width} * level.height * level.depth * 4;
				if (index + 1 == levels) break;
				level.width = std::max(1, level.width / 2);
				level.height = std::max(1, level.height / 2);
				level.depth = std::max(1, level.depth / 2);
				if (swizzled) level.pitch = level.row_bytes();
			}
			chain.source_bytes = chain.source_face_stride - level.pitch + level.row_bytes();
			if (swizzled && dimension == texture_dimension_cubemap)
				chain.source_face_stride = utils::align(chain.source_face_stride, CELL_GCM_TEXTURE_SWIZZLED_CUBEMAP_FACE_ALIGN_OFFSET);
			chain.source_bytes += (faces() - 1) * chain.source_face_stride;
			chain.decoded_bytes = faces() * chain.decoded_face_stride;
			return chain;
		}

		constexpr u64 source_bytes() const { return layout().source_bytes; }
		constexpr u64 end() const { return address + source_bytes(); }
		constexpr usz decoded_bytes() const { return layout().decoded_bytes; }

		constexpr bool valid(u32 local_size) const
		{
			const auto storage = block();
			if (!storage.bytes || !width || !height || width > scanout::max_dimension || height > scanout::max_dimension ||
				address % storage.bytes || pitch % storage.bytes ||
				(swizzled && pitch != row_bytes()))
				return false;
			switch (dimension)
			{
			case texture_dimension_cubemap:
				if (width != height || address % CELL_GCM_TEXTURE_CUBEMAP_ALIGN_OFFSET) return false;
				[[fallthrough]];
			case texture_dimension_2d:
				if (depth != 1) return false;
				if (swizzled && storage.width == 1)
				{
					const u32 side = std::min(width, height);
					if (!std::has_single_bit(side) || std::max(width, height) % side) return false;
				}
				break;
			case texture_dimension_3d:
				if (storage.width != 1 || !depth || std::max({width, height, depth}) > max_volume_dimension) return false;
				if (swizzled && (!std::has_single_bit(width) || !std::has_single_bit(height) || !std::has_single_bit(depth))) return false;
				break;
			default: return false;
			}
			if (storage.height == 4 && levels > 1 && (!std::has_single_bit(width) || !std::has_single_bit(height)))
				return false;
			const auto chain = layout();
			return chain.source_bytes && chain.source_bytes <= max_bytes && chain.decoded_bytes <= max_bytes &&
				memory::valid_range(address, address + chain.source_bytes, io, local_size);
		}
	};

	enum class mip_filter : u8 { none, nearest, linear };

	struct sampler_key
	{
		rsx::texture_wrap_mode wrap_s, wrap_t, wrap_r;
		bool min_linear, mag_linear;
		mip_filter mip = mip_filter::none;
		u16 min_lod = 0, max_lod = 0;
		u8 anisotropy = 1;

		auto operator<=>(const sampler_key&) const = default;
	};

	constexpr std::optional<sampler_key> decode_sampler(u32 address, u32 filter, u32 control = 0, u16 levels = 1,
		u32 aniso_override = 0, rsx::texture_dimension_extended dimension = texture_dimension_2d)
	{
		using enum rsx::texture_wrap_mode;
		const auto wrap_mode = [](u32 value)
		{
			const auto mode = static_cast<rsx::texture_wrap_mode>(value & 15);
			return mode == clamp ? clamp_to_edge : mode;
		};
		const auto wrap_s = wrap_mode(address);
		const auto wrap_t = wrap_mode(address >> 8);
		const auto wrap_r = dimension == texture_dimension_2d ? clamp_to_edge : wrap_mode(address >> 16);
		for (const auto mode : {wrap_s, wrap_t, wrap_r})
			if (mode != wrap && mode != mirror && mode != clamp_to_edge) return std::nullopt;

		const u32 min_filter = (filter >> 16) & 7;
		const u32 mag_filter = (filter >> 24) & 7;
		if (min_filter < CELL_GCM_TEXTURE_NEAREST || min_filter > CELL_GCM_TEXTURE_LINEAR_LINEAR ||
			(mag_filter != CELL_GCM_TEXTURE_NEAREST && mag_filter != CELL_GCM_TEXTURE_LINEAR))
			return std::nullopt;
		const bool linear = min_filter == CELL_GCM_TEXTURE_LINEAR || min_filter == CELL_GCM_TEXTURE_LINEAR_NEAREST ||
			min_filter == CELL_GCM_TEXTURE_LINEAR_LINEAR;
		const u32 min_lod = (control >> 19) & 0xfff, max_lod = (control >> 7) & 0xfff;
		if (!levels || levels > max_levels || min_lod > max_lod) return std::nullopt;
		sampler_key key{wrap_s, wrap_t, wrap_r, linear, mag_filter == CELL_GCM_TEXTURE_LINEAR};
		constexpr std::array<u8, 8> ratios{1, 2, 4, 6, 8, 10, 12, 16};
		key.anisotropy = ratios[(control >> 4) & 7];
		if (aniso_override && std::find(ratios.begin(), ratios.end(), aniso_override) != ratios.end())
			key.anisotropy = static_cast<u8>(aniso_override);
		if (levels > 1 && min_filter >= CELL_GCM_TEXTURE_NEAREST_NEAREST)
		{
			const u32 last = (levels - 1u) << 8;
			key.mip = min_filter >= CELL_GCM_TEXTURE_NEAREST_LINEAR ? mip_filter::linear : mip_filter::nearest;
			key.min_lod = std::min(min_lod, last);
			key.max_lod = std::min(max_lod, last);
		}
		return key;
	}

	using channel_map = std::array<u8, 4>;
	static_assert(sizeof(channel_map) == 4);

	inline std::optional<channel_map> decode_remap(u32 control)
	{
		if (control >> 16) return std::nullopt;
		const auto remap = rsx::decode_remap_encoding(control);
		for (const auto mode : remap.control_map)
			if (mode > CELL_GCM_TEXTURE_REMAP_REMAP) return std::nullopt;
		const auto argb = remap.remap(channel_map{3, 0, 1, 2}, u8{4}, u8{5});
		return channel_map{argb[1], argb[2], argb[3], argb[0]};
	}

	struct binding
	{
		image_key image;
		sampler_key sampler;
		channel_map remap;
	};

	template <typename Map>
	std::optional<binding> describe(const rsx::rsx_state& regs, u32 unit, u32 local_size, u32 aniso_override, Map map_main)
	{
		if (unit >= regs.fragment_textures.size()) return std::nullopt;
		const auto& raw = regs.registers;
		const u32 base = unit * 8;
		const u32 control = raw[NV4097_SET_TEXTURE_CONTROL0 + base];
		const u32 format = raw[NV4097_SET_TEXTURE_FORMAT + base];
		const u32 address = raw[NV4097_SET_TEXTURE_ADDRESS + base];
		const u32 filter = raw[NV4097_SET_TEXTURE_FILTER + base];
		const u32 offset = raw[NV4097_SET_TEXTURE_OFFSET + base] & 0x7fff'ffff;
		const bool main = (format & 3) == CELL_GCM_LOCATION_MAIN + 1;
		constexpr u32 flags = CELL_GCM_TEXTURE_BORDER_COLOR << 3;
		constexpr u32 aniso_bias_remap_gamma = (15u << 4) | (15u << 12) | (0xffu << 20);
		constexpr u32 lod_bias_signed = 0x1fff | (15u << 28);
		if (!(control >> 31) || (control & (1u << 2)) ||
			(address & aniso_bias_remap_gamma) || (filter & lod_bias_signed) ||
			(!main && ((format & 3) != CELL_GCM_LOCATION_LOCAL + 1 || local_size > scanout::max_local_bytes || offset >= local_size)))
			return std::nullopt;

		const u32 rect = raw[NV4097_SET_TEXTURE_IMAGE_RECT + base];
		const u32 control3 = raw[NV4097_SET_TEXTURE_CONTROL3 + unit];
		const u8 type = static_cast<u8>(format >> 8);
		image_key image{main ? 0u : rsx::constants::local_mem_base + offset, control3 & 0xfffff,
			static_cast<u16>(rect >> 16), static_cast<u16>(rect), static_cast<u8>(type & ~CELL_GCM_TEXTURE_LN), !(type & CELL_GCM_TEXTURE_LN)};
		switch (format & 0xfc)
		{
		case flags | (CELL_GCM_TEXTURE_DIMENSION_2 << 4): break;
		case flags | (CELL_GCM_TEXTURE_DIMENSION_2 << 4) | (1u << 2):
			image.dimension = texture_dimension_cubemap;
			break;
		case flags | (CELL_GCM_TEXTURE_DIMENSION_3 << 4):
			image.dimension = texture_dimension_3d;
			image.depth = static_cast<u16>(control3 >> 20);
			break;
		default: return std::nullopt;
		}
		if (image.swizzled) image.pitch = image.row_bytes();
		image.levels = std::min(static_cast<u16>(format >> 16), image.level_limit());
		if (main)
		{
			image.io = offset;
			image.address = map_main(offset, image.source_bytes());
		}
		const auto sampler = decode_sampler(address, filter, control, image.levels, aniso_override, image.dimension);
		const auto remap = decode_remap(raw[NV4097_SET_TEXTURE_CONTROL1 + base]);
		if (!sampler || !remap || !image.valid(local_size)) return std::nullopt;
		return binding{image, *sampler, *remap};
	}

	inline std::optional<binding> describe(const rsx::rsx_state& regs, u32 unit, u32 local_size, u32 aniso_override = 0)
	{
		return describe(regs, unit, local_size, aniso_override, [](u32, u64) { return 0u; });
	}

	constexpr u8 unorm8(u32 bits, u32 mask)
	{
		return static_cast<u8>(((bits & mask) * 255 + mask / 2) / mask);
	}

	inline bool decode_texel(u8 format, const u8* texel, std::array<u8, 4>& bgra)
	{
		switch (format)
		{
		case CELL_GCM_TEXTURE_B8: bgra = {texel[0], texel[0], texel[0], 255}; return true;
		case CELL_GCM_TEXTURE_G8B8: bgra = {texel[1], texel[0], texel[1], texel[0]}; return true;
		case CELL_GCM_TEXTURE_A8R8G8B8: bgra = {texel[3], texel[2], texel[1], texel[0]}; return true;
		case CELL_GCM_TEXTURE_D8R8G8B8: bgra = {texel[3], texel[2], texel[1], 255}; return true;
		}

		const u32 bits = (u32{texel[0]} << 8) | texel[1];
		switch (format)
		{
		case CELL_GCM_TEXTURE_R5G6B5:
			bgra = {unorm8(bits, 31), unorm8(bits >> 5, 63), unorm8(bits >> 11, 31), 255};
			break;
		case CELL_GCM_TEXTURE_R6G5B5:
			bgra = {unorm8(bits, 31), unorm8(bits >> 5, 31), unorm8(bits >> 10, 63), 255};
			break;
		case CELL_GCM_TEXTURE_A1R5G5B5:
		case CELL_GCM_TEXTURE_D1R5G5B5:
			bgra = {unorm8(bits, 31), unorm8(bits >> 5, 31), unorm8(bits >> 10, 31),
				static_cast<u8>(format == CELL_GCM_TEXTURE_D1R5G5B5 || (bits & 0x8000) ? 255 : 0)};
			break;
		case CELL_GCM_TEXTURE_R5G5B5A1:
			bgra = {unorm8(bits >> 1, 31), unorm8(bits >> 6, 31), unorm8(bits >> 11, 31), unorm8(bits, 1)};
			break;
		case CELL_GCM_TEXTURE_A4R4G4B4:
			bgra = {unorm8(bits, 15), unorm8(bits >> 4, 15), unorm8(bits >> 8, 15), unorm8(bits >> 12, 15)};
			break;
		default: return false;
		}
		return true;
	}

	inline bool decode_level(const image_key& image, std::span<const u8> source, std::span<u8> output)
	{
		if (image.levels != 1 || image.faces() != 1 || !image.valid(scanout::max_local_bytes) ||
			source.size() < image.source_bytes() || output.size() < image.decoded_bytes())
			return false;

		const auto storage = image.block();
		if (storage.width == 1)
		{
			u32 column_mask = 0, row_mask = 0, slice_mask = 0;
			if (image.swizzled)
			{
				u32 shift = 0;
				for (u32 bit = 1; bit < std::max({image.width, image.height, image.depth}); bit <<= 1)
				{
					if (bit < image.width) column_mask |= 1u << shift++;
					if (bit < image.height) row_mask |= 1u << shift++;
					if (bit < image.depth) slice_mask |= 1u << shift++;
				}
			}
			u32 slice_offset = 0;
			for (u32 slice = 0; slice < image.depth; ++slice)
			{
				u32 row_offset = 0;
				for (u32 row = 0; row < image.height; ++row)
				{
					u32 column_offset = 0;
					for (u32 column = 0; column < image.width; ++column)
					{
						const u32 offset = image.swizzled ? (slice_offset | row_offset | column_offset) * storage.bytes :
							(slice * image.height + row) * image.pitch + column * storage.bytes;
						std::array<u8, 4> bgra;
						if (!decode_texel(image.format, source.data() + offset, bgra)) return false;
						std::memcpy(output.data(), bgra.data(), 4);
						output = output.subspan(4);
						column_offset = (column_offset - column_mask) & column_mask;
					}
					row_offset = (row_offset - row_mask) & row_mask;
				}
				slice_offset = (slice_offset - slice_mask) & slice_mask;
			}
			return true;
		}

		if (storage.width == 2)
		{
			const u32 red = image.format == CELL_GCM_TEXTURE_COMPRESSED_B8R8_G8R8 ? 1 : 0;
			for (u32 row = 0; row < image.height; ++row)
			for (u32 column = 0; column < image.width; ++column)
			{
				const auto* pair = source.data() + row * image.pitch + (column / 2) * 4;
				output[0] = pair[1 - red];
				output[1] = pair[3 - red];
				output[2] = pair[red + (column % 2) * 2];
				output[3] = 255;
				output = output.subspan(4);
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
				std::memcpy(block, source.data() + row * image.pitch + column * storage.bytes, storage.bytes);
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

	inline bool decode_bgra(const image_key& image, std::span<const u8> source, std::span<u8> output)
	{
		const auto chain = image.layout();
		if (!image.valid(scanout::max_local_bytes) || source.size() < chain.source_bytes || output.size() < chain.decoded_bytes)
			return false;
		for (u32 face = 0; face < image.faces(); ++face)
		for (u32 index = 0; index < image.levels; ++index)
		{
			const auto level = chain.subresource(face, index);
			const image_key key{static_cast<u32>(image.address + level.source_offset), level.pitch, level.width, level.height,
				image.format, image.swizzled, 1, image.dimension == texture_dimension_3d ? texture_dimension_3d : texture_dimension_2d, level.depth,
				image.io == memory::local ? memory::local : static_cast<u32>(image.io + level.source_offset)};
			if (!decode_level(key, source.subspan(level.source_offset), output.subspan(level.decoded_offset))) return false;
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
