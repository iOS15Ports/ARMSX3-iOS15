#pragma once

#include "MTLScanout.h"
#include "Emu/RSX/Core/RSXDrawState.h"
#include "Emu/RSX/Core/RSXFrameBuffer.h"

#include <compare>
#include <list>
#include <optional>
#include <utility>

namespace mtl
{
	enum class pixel_format : u8
	{
		invalid, bgra8, rgba8, depth32, depth32_stencil8,
	};

	constexpr pixel_format map_format(rsx::surface_color_format color)
	{
		using enum rsx::surface_color_format;
		switch (color)
		{
		case a8r8g8b8:
		case x8r8g8b8_z8r8g8b8:
		case x8r8g8b8_o8r8g8b8: return pixel_format::bgra8;
		case a8b8g8r8:
		case x8b8g8r8_z8b8g8r8:
		case x8b8g8r8_o8b8g8r8: return pixel_format::rgba8;
		default: return pixel_format::invalid;
		}
	}

	constexpr pixel_format map_format(rsx::surface_depth_format2 depth)
	{
		switch (depth)
		{
		case rsx::surface_depth_format2::z16_uint: return pixel_format::depth32;
		case rsx::surface_depth_format2::z24s8_uint: return pixel_format::depth32_stencil8;
		default: return pixel_format::invalid;
		}
	}

	struct surface_key
	{
		u32 address = 0, pitch = 0;
		u16 width = 0, height = 0;
		rsx::surface_color_format color{};
		rsx::surface_depth_format2 depth{};

		bool operator==(const surface_key&) const = default;

		constexpr pixel_format format() const
		{
			if (depth == rsx::surface_depth_format2{})
				return map_format(color);
			return color == rsx::surface_color_format{} ? map_format(depth) : pixel_format::invalid;
		}

		constexpr u32 guest_bpp() const { return format() == pixel_format::depth32 ? 2 : 4; }
		constexpr u64 end() const { return height ? u64{address} + u64{pitch} * (height - 1) + width * guest_bpp() : address; }
		constexpr usz texture_bytes() const { return usz{width} * height * (format() == pixel_format::depth32_stencil8 ? 8 : 4); }

		constexpr bool valid(u32 local_size) const
		{
			return format() != pixel_format::invalid && width && height && width <= scanout::max_dimension && height <= scanout::max_dimension &&
				pitch >= width * guest_bpp() && pitch <= scanout::max_dimension * 4 && !(address % guest_bpp()) && !(pitch % guest_bpp()) &&
				address >= rsx::constants::local_mem_base && local_size <= scanout::max_local_bytes && end() <= u64{rsx::constants::local_mem_base} + local_size;
		}

		constexpr bool matches(u32 base, const scanout::layout& image) const
		{
			return image.bytes && base == address && pitch == image.pitch && width == image.width && height == image.height &&
				((format() == pixel_format::bgra8 && image.color == scanout::format::xrgb) ||
				 (format() == pixel_format::rgba8 && image.color == scanout::format::xbgr));
		}
	};

	using color_tag = std::array<u32, 3>;

	template <typename Layout, typename ReadPixel>
	std::optional<color_tag> sample_color(u32 address, const Layout& image, ReadPixel read_pixel)
	{
		color_tag tag{};
		if (!image.width || !image.height || !read_pixel(address, tag[0]) ||
			!read_pixel(address + (image.height / 2) * image.pitch + (image.width / 2) * 4, tag[1]) ||
			!read_pixel(address + (image.height - 1) * image.pitch + (image.width - 1) * 4, tag[2]))
			return std::nullopt;
		return tag;
	}

	using framebuffer = std::array<surface_key, rsx::limits::color_buffers_count + 1>;

	constexpr framebuffer attachments(const rsx::framebuffer_layout& layout)
	{
		framebuffer result{};
		for (usz index = 0; index < layout.color_addresses.size(); ++index)
		{
			if ((static_cast<u8>(layout.target) & (1u << index)) && layout.color_addresses[index])
				result[index] = {layout.color_addresses[index], layout.actual_color_pitch[index], layout.width, layout.height, layout.color_format};
		}
		if (layout.zeta_address)
			result.back() = {layout.zeta_address, layout.actual_zeta_pitch, layout.width, layout.height, {}, layout.depth_format};
		return result;
	}

	constexpr bool can_bind(const rsx::framebuffer_layout& layout, const framebuffer& keys, usz index, u32 local_size)
	{
		const auto& key = keys[index];
		return layout.aa_mode == rsx::surface_antialiasing::center_1_sample && layout.raster_type == rsx::surface_raster_type::linear &&
			key.valid(local_size) && std::none_of(keys.begin(), keys.end(), [&](const auto& other)
			{
				return &other != &key && other.address && key.address < other.end() && other.address < key.end();
			});
	}

	constexpr rsx::scissor_state clear_region(const rsx::framebuffer_layout& layout, rsx::scissor_state region)
	{
		region.x2 = std::min(region.x2, layout.width);
		region.y2 = std::min(region.y2, layout.height);
		if (region.x1 >= region.x2 || region.y1 >= region.y2)
			return {};
		return region;
	}

	struct surface_contents
	{
		u32 defined = 0;
		u32 uniform = 0;
		std::array<u8, 4> rgba{};
		float depth = 0.f;
		u8 stencil = 0;

		constexpr bool direct_blit(const scanout::layout& image, u32 width, u32 height) const
		{
			return image.color == scanout::format::xrgb && width == image.width && height == image.height &&
				(uniform & RSX_GCM_CLEAR_ALPHA_BIT) && rgba[3] == 255;
		}
	};

	struct clear_plan
	{
		u32 mask;
		surface_contents contents;
	};

	constexpr u32 clear_mask(const surface_key& key, const rsx::clear_state& clear)
	{
		switch (key.format())
		{
		case pixel_format::bgra8:
		case pixel_format::rgba8: return clear.color_mask & RSX_GCM_CLEAR_COLOR_RGBA_MASK;
		case pixel_format::depth32: return clear.mask & RSX_GCM_CLEAR_DEPTH_BIT;
		case pixel_format::depth32_stencil8:
			return clear.mask & (clear.stencil_write_mask ? RSX_GCM_CLEAR_DEPTH_STENCIL_MASK : RSX_GCM_CLEAR_DEPTH_BIT);
		default: return 0;
		}
	}

	constexpr std::optional<clear_plan> plan_clear(const surface_key& key, const rsx::clear_state& clear, bool full, surface_contents previous)
	{
		constexpr u32 depth = RSX_GCM_CLEAR_DEPTH_BIT;
		constexpr u32 stencil = RSX_GCM_CLEAR_STENCIL_BIT;
		u32 mask = clear_mask(key, clear);
		if (!mask)
			return clear_plan{0, previous};
		if (!full && (mask & ~previous.defined))
			return std::nullopt;

		u32 changed = 0;
		if (mask & RSX_GCM_CLEAR_COLOR_RGBA_MASK)
		{
			using enum rsx::surface_color_format;
			std::array values{clear.color_r, clear.color_g, clear.color_b, clear.color_a};
			if (key.color != a8r8g8b8 && key.color != a8b8g8r8)
			{
				values[3] = key.color == x8r8g8b8_o8r8g8b8 || key.color == x8b8g8r8_o8b8g8r8 ? 255 : 0;
				mask |= RSX_GCM_CLEAR_ALPHA_BIT;
			}
			const u32 required = RSX_GCM_CLEAR_COLOR_RGB_MASK | previous.defined;
			if (required & ~(mask | previous.uniform))
				return std::nullopt;
			for (usz channel = 0; channel < values.size(); ++channel)
			{
				const u32 bit = RSX_GCM_CLEAR_RED_BIT << channel;
				if ((mask & bit) && previous.rgba[channel] != values[channel])
				{
					changed |= bit;
					previous.rgba[channel] = values[channel];
				}
			}
		}
		else
		{
			if (!full && (previous.defined & ~(mask | previous.uniform)))
				return std::nullopt;
			if ((mask & depth) && previous.depth != clear.depth_value)
			{
				changed |= depth;
				previous.depth = clear.depth_value;
			}
			if (mask & stencil)
			{
				const u8 bits = clear.stencil_write_mask;
				if (bits != 0xff && !(previous.uniform & stencil))
					return std::nullopt;
				if ((previous.stencil ^ clear.stencil_value) & bits)
					changed |= stencil;
				previous.stencil = (previous.stencil & ~bits) | (clear.stencil_value & bits);
			}
		}

		previous.defined |= mask;
		previous.uniform = full ? previous.uniform | mask : previous.uniform & ~changed;
		return clear_plan{mask, previous};
	}

	template <typename Key, typename Resource>
	class image_cache
	{
		struct entry
		{
			Key key;
			Resource resource;
			usz bytes;
		};

		std::list<entry> m_entries;
		usz m_bytes = 0;

	public:
		static constexpr usz byte_limit = 64 * 1024 * 1024;
		static constexpr usz entry_limit = 32;

		template <typename Predicate>
		Resource* find_if(Predicate matches)
		{
			const auto found = std::find_if(m_entries.begin(), m_entries.end(), [&](const entry& item) { return matches(item.key); });
			if (found == m_entries.end())
				return nullptr;
			m_entries.splice(m_entries.begin(), m_entries, found);
			return &found->resource;
		}

		Resource* find(const Key& key)
		{
			return find_if([&](const Key& candidate) { return candidate == key; });
		}

		template <typename Visit>
		void for_each(Visit visit) const
		{
			for (const auto& item : m_entries) visit(item.key, item.resource);
		}

		bool overlaps(u32 address, u32 bytes) const
		{
			return std::any_of(m_entries.begin(), m_entries.end(), [&](const entry& item)
			{
				return address < item.key.end() && item.key.address < u64{address} + bytes;
			});
		}

		void invalidate(u32 start, u64 end, const Key* keep = nullptr)
		{
			if (start >= end)
				return;
			m_entries.remove_if([&](const entry& item)
			{
				if (start >= item.key.end() || end <= item.key.address || (keep && item.key == *keep))
					return false;
				m_bytes -= item.bytes;
				return true;
			});
		}

		void invalidate_blit(const rsx::blit_dst_info& dst)
		{
			if (dst.rsx_address < rsx::constants::local_mem_base || !dst.clip_height || !dst.clip_width)
				return;
			if (dst.swizzled)
			{
				invalidate(rsx::constants::local_mem_base, 1ull << 32);
				return;
			}

			const u64 start = dst.rsx_address + u64{dst.offset_y} * dst.pitch + dst.offset_x * dst.bpp;
			const u64 end = start + u64{dst.pitch} * (dst.clip_height - 1) + dst.clip_width * dst.bpp;
			if (start <= 0xffff'ffffu)
				invalidate(static_cast<u32>(start), end);
		}

		Resource* insert(const Key& key, Resource resource, usz bytes)
		{
			if (!bytes || bytes > byte_limit)
				return nullptr;
			invalidate(key.address, key.end());
			while (m_entries.size() >= entry_limit || m_bytes > byte_limit - bytes)
			{
				m_bytes -= m_entries.back().bytes;
				m_entries.pop_back();
			}
			m_bytes += bytes;
			return &m_entries.emplace_front(entry{key, std::move(resource), bytes}).resource;
		}
	};

	template <typename Resource>
	using surface_cache = image_cache<surface_key, Resource>;

	struct depth_key
	{
		rsx::comparison_function compare = rsx::comparison_function::always;
		bool write = false;

		auto operator<=>(const depth_key&) const = default;
	};

	struct blend_key
	{
		bool enabled = false;
		rsx::blend_factor src_rgb{}, dst_rgb{}, src_alpha{}, dst_alpha{};

		auto operator<=>(const blend_key&) const = default;
	};

	struct pipeline_key
	{
		u64 vertex_shader, fragment_shader;
		u16 vertex_inputs;
		std::array<pixel_format, rsx::limits::color_buffers_count> colors;
		pixel_format depth;
		u32 color_mask;
		blend_key blend;
		depth_key depth_stencil;
		rsx::cull_face cull;
		rsx::front_face winding;

		auto operator<=>(const pipeline_key&) const = default;
	};

	template <typename Shader>
	std::optional<pipeline_key> prepare_pipeline(const Shader& vertex, const Shader& fragment, const framebuffer& bound, u16 uploaded = 0)
	{
		if (!vertex.resource || !fragment.resource || !vertex.layout.vertex_inputs || vertex.layout.fragment_outputs ||
			(fragment.layout.varyings & ~vertex.layout.varyings) || vertex.layout.texture_samplers || fragment.layout.texture_samplers != uploaded ||
			fragment.layout.fragment_outputs != 1 || !bound[0].address)
			return std::nullopt;

		pipeline_key key{};
		key.vertex_shader = vertex.id;
		key.fragment_shader = fragment.id;
		key.vertex_inputs = vertex.layout.vertex_inputs;
		key.colors[0] = bound[0].format();
		key.depth = bound.back().format();
		return key;
	}
}
