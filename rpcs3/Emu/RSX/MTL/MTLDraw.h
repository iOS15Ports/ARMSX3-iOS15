#pragma once

#include "MTLSurface.h"
#include "Emu/RSX/rsx_methods.h"

#include <bit>
#include <span>

namespace mtl::draw
{
	constexpr u32 max_elements = 32768;
	constexpr u32 max_fetch_bytes = 16 * 1024 * 1024;
	using attribute = std::array<float, 4>;

	inline framebuffer framebuffer_keys(const rsx::framebuffer_layout& layout, const rsx::rsx_state& regs)
	{
		auto keys = attachments(layout);
		for (u32 index = 0; index < keys.size(); ++index)
		{
			if (!keys[index].address) continue;
			const bool depth = index == keys.size() - 1;
			const u32 dma = depth ? regs.surface_z_dma() : regs.surface_dma(index);
			if (dma == CELL_GCM_CONTEXT_DMA_MEMORY_HOST_BUFFER || dma == CELL_GCM_LOCATION_MAIN)
				keys[index].io = depth ? regs.surface_z_offset() : regs.surface_offset(index);
		}
		return keys;
	}

	constexpr std::optional<blend_key> decode_blend(u32 enabled, u32 equation, u32 source, u32 destination)
	{
		if (!enabled)
			return blend_key{};
		if (enabled != 1 || equation != (CELL_GCM_FUNC_ADD | (u32{CELL_GCM_FUNC_ADD} << 16)))
			return std::nullopt;
		const blend_key blend{true, static_cast<rsx::blend_factor>(source & 0xffff), static_cast<rsx::blend_factor>(destination & 0xffff),
			static_cast<rsx::blend_factor>(source >> 16), static_cast<rsx::blend_factor>(destination >> 16)};
		for (auto factor : {blend.src_rgb, blend.dst_rgb, blend.src_alpha, blend.dst_alpha})
		{
			using enum rsx::blend_factor;
			if (factor != zero && factor != one && factor != src_alpha && factor != one_minus_src_alpha)
				return std::nullopt;
		}
		return blend;
	}

	inline bool configure_state(const rsx::rsx_state& regs, pipeline_key& key)
	{
		const auto& raw = regs.registers;
		const auto aa = static_cast<rsx::surface_antialiasing>((raw[NV4097_SET_SURFACE_FORMAT] >> 12) & 15);
		if (raw[NV4097_SET_SHADE_MODE] != CELL_GCM_SMOOTH || regs.clip_planes_mask() || regs.two_side_light_en() ||
			regs.point_sprite_enabled() || regs.polygon_stipple_enabled() || raw[NV4097_SET_ALPHA_TEST_ENABLE] ||
			!key.samples || key.samples != sample_count(aa) || regs.msaa_enabled() != (key.samples > 1) ||
			regs.msaa_alpha_to_coverage_enabled() || regs.msaa_alpha_to_one_enabled() || regs.msaa_sample_mask() != 0xffff ||
			regs.framebuffer_srgb_enabled() || regs.dither_enabled() || regs.logic_op_enabled() || regs.surface_is_swizzle_remapped() ||
			raw[NV4097_SET_FRONT_POLYGON_MODE] != CELL_GCM_POLYGON_MODE_FILL || raw[NV4097_SET_BACK_POLYGON_MODE] != CELL_GCM_POLYGON_MODE_FILL ||
			raw[NV4097_SET_POLY_SMOOTH_ENABLE] || regs.poly_offset_fill_enabled() || regs.stencil_test_enabled() || regs.depth_bounds_test_enabled() ||
			regs.depth_clamp_enabled() || !regs.depth_clip_enabled() || regs.depth_clip_ignore_w() || regs.clip_min() != 0.f || regs.clip_max() != 1.f ||
			!rsx::to_comparison_function(raw[NV4097_SET_ALPHA_FUNC]) || !rsx::to_front_face(raw[NV4097_SET_FRONT_FACE]))
			return false;

		key.winding = regs.front_face_mode();
		key.cull = {};
		if (regs.cull_face_enabled())
		{
			if (raw[NV4097_SET_CULL_FACE] != CELL_GCM_FRONT && raw[NV4097_SET_CULL_FACE] != CELL_GCM_BACK)
				return false;
			key.cull = regs.cull_face_mode();
		}
		key.depth_stencil = {};
		if (regs.depth_test_enabled())
		{
			if (key.depth == pixel_format::invalid || !rsx::to_comparison_function(raw[NV4097_SET_DEPTH_FUNC]))
				return false;
			key.depth_stencil = {regs.depth_func(), regs.depth_write_enabled()};
		}
		else if (key.depth != pixel_format::invalid)
			return false;

		const auto blend = decode_blend(regs.blend_enabled_mask(), raw[NV4097_SET_BLEND_EQUATION],
			raw[NV4097_SET_BLEND_FUNC_SFACTOR], raw[NV4097_SET_BLEND_FUNC_DFACTOR]);
		if (!blend || (raw[NV4097_SET_COLOR_MASK] & 0xfefefefe))
			return false;
		key.blend = *blend;
		key.color_mask = 0;
		if (regs.color_mask_r(0)) key.color_mask |= RSX_GCM_CLEAR_RED_BIT;
		if (regs.color_mask_g(0)) key.color_mask |= RSX_GCM_CLEAR_GREEN_BIT;
		if (regs.color_mask_b(0)) key.color_mask |= RSX_GCM_CLEAR_BLUE_BIT;
		if (regs.color_mask_a(0)) key.color_mask |= RSX_GCM_CLEAR_ALPHA_BIT;
		return key.color_mask != 0;
	}

	constexpr bool can_load(const pipeline_key& key, const surface_contents& color, const surface_contents* depth)
	{
		return !((RSX_GCM_CLEAR_COLOR_RGB_MASK | key.color_mask) & ~color.defined) &&
			(key.depth == pixel_format::invalid || (depth && (depth->defined & RSX_GCM_CLEAR_DEPTH_BIT)));
	}

	constexpr void mark_written(const pipeline_key& key, surface_contents& color, surface_contents* depth)
	{
		color.uniform &= ~key.color_mask;
		if (depth && key.depth_stencil.write)
			depth->uniform &= ~RSX_GCM_CLEAR_DEPTH_BIT;
	}

	struct range
	{
		u32 first, count;
	};

	struct stream
	{
		u32 address = 0, bytes = 0;
	};

	constexpr stream local_stream(u32 local_size, u32 offset, range elements, u32 stride, u32 size)
	{
		if (!elements.count || elements.count > max_elements || !size || local_size > scanout::max_local_bytes || (stride && stride < size))
			return {};
		const u64 start = u64{offset} + u64{elements.first} * stride;
		const u64 length = u64{elements.count - 1} * stride + size;
		if (start >= local_size || length > local_size - start || length > max_fetch_bytes)
			return {};
		return {rsx::constants::local_mem_base + static_cast<u32>(start), static_cast<u32>(length)};
	}

	constexpr u32 element_count(rsx::primitive_type primitive, u32 count)
	{
		if (count < 3 || count > max_elements)
			return 0;
		using enum rsx::primitive_type;
		switch (primitive)
		{
		case triangles: return count % 3 ? 0 : count;
		case triangle_strip: return count;
		case triangle_fan: return (count - 2) * 3;
		case quads: return count % 4 ? 0 : count / 4 * 6;
		default: return 0;
		}
	}

	constexpr u32 read_be(const u8* data, u32 bytes)
	{
		u32 value = 0;
		for (u32 index = 0; index < bytes; ++index)
			value = (value << 8) | data[index];
		return value;
	}

	inline range make_indices(rsx::primitive_type primitive, range input, std::span<const u8> source, u32 index_size,
		u32 base_index, std::span<u32> output)
	{
		if (output.empty() || output.size() != element_count(primitive, input.count) ||
			(index_size && index_size != 2 && index_size != 4) || source.size() != input.count * index_size)
			return {};

		u32 minimum = ~0u, maximum = 0;
		for (u32 index = 0; index < output.size(); ++index)
		{
			u32 element = index;
			if (primitive == rsx::primitive_type::triangle_fan)
				element = index % 3 ? index / 3 + index % 3 : 0;
			else if (primitive == rsx::primitive_type::quads)
			{
				constexpr u32 corners[] = {0, 1, 2, 2, 3, 0};
				element = index / 6 * 4 + corners[index % 6];
			}
			const u32 value = index_size ? read_be(source.data() + element * index_size, index_size) : element;
			output[index] = value;
			minimum = std::min(minimum, value);
			maximum = std::max(maximum, value);
		}
		if (!index_size)
			return input;

		const u32 first = rsx::get_index_from_base(minimum, base_index);
		if (maximum > 0xfffff || maximum - minimum >= max_elements || first + (maximum - minimum) > 0xfffff)
			return {};
		for (auto& value : output)
			value -= minimum;
		return {first, maximum - minimum + 1};
	}

	constexpr u32 vertex_size(rsx::vertex_base_type type, u32 lanes)
	{
		if (!lanes || lanes > 4)
			return 0;
		using enum rsx::vertex_base_type;
		switch (type)
		{
		case f: return lanes * 4;
		case sf:
		case s1:
		case s32k: return lanes * 2;
		case ub: return lanes;
		case ub256: return lanes == 4 ? 4 : 0;
		default: return 0;
		}
	}

	inline bool unpack_stream(rsx::vertex_base_type type, u32 lanes, u32 stride, std::span<const u8> source,
		std::span<attribute> output, u32 inputs, u32 slot)
	{
		const u32 bytes = vertex_size(type, lanes);
		if (!bytes || slot >= inputs || output.empty() || output.size() % inputs || output.size() / inputs > max_elements ||
			(stride && stride < bytes) || source.size() < (output.size() / inputs - 1) * stride + bytes)
			return false;

		const u32 component = bytes / lanes;
		for (usz vertex = 0; vertex < output.size() / inputs; ++vertex)
		{
			auto& value = output[vertex * inputs + slot];
			const float missing = type == rsx::vertex_base_type::s1 ? 0.5f / 32767.5f : 0.f;
			value = {missing, missing, missing, 1.f};
			for (u32 lane = 0; lane < lanes; ++lane)
			{
				const u32 raw = read_be(source.data() + vertex * stride + lane * component, component);
				using enum rsx::vertex_base_type;
				switch (type)
				{
				case f: value[lane] = std::bit_cast<float>(raw); break;
				case sf: value[lane] = rsx::decode_fp16(static_cast<u16>(raw)); break;
				case s1: value[lane] = (static_cast<s16>(raw) + 0.5f) / 32767.5f; break;
				case s32k: value[lane] = static_cast<s16>(raw); break;
				case ub: value[lane] = raw / 255.f; break;
				case ub256: value[lane] = static_cast<float>(raw); break;
				default: return false;
				}
			}
		}
		return true;
	}
}
