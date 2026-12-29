import itertools
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from source_helpers import brace_block


EMU = Path(__file__).resolve().parents[2] / "rpcs3" / "Emu"


SCANOUT_DRIVER = r"""
#include "MTLScanout.h"
#include <cassert>

using namespace mtl::scanout;
struct buffer
{
	std::uint32_t offset, pitch, width, height;
};

constexpr auto padded = validate(buffer{4, 12, 2, 2}, format::xrgb, 24);
static_assert(padded.bytes == 20 && padded.pitch == 12 && padded.can_snapshot());
static_assert(!validate(buffer{4, 12, 2, 2}, format::xrgb, 23).bytes);
static_assert(!validate(buffer{0, 8, 2, 2}, static_cast<format>(2), 16).bytes);
static_assert(!validate(buffer{0, 8, 2, 2}, static_cast<format>(255), 16).bytes);
static_assert(!validate(buffer{0, 8, 0, 2}, format::xrgb, 16).bytes);
static_assert(!validate(buffer{0, 8, 2, 0}, format::xrgb, 16).bytes);
static_assert(!validate(buffer{0, 4, 2, 2}, format::xrgb, 16).bytes);
static_assert(!validate(buffer{0, 11, 2, 2}, format::xrgb, 32).bytes);
static_assert(!validate(buffer{1, 8, 2, 2}, format::xrgb, 32).bytes);
static_assert(!validate(buffer{16, 4, 1, 1}, format::xrgb, 16).bytes);
static_assert(validate(buffer{0x0ffffffc, 0, 1, 1}, format::xrgb, 0x10000000).bytes == 4);
static_assert(!validate(buffer{0, 4, 1, 1}, format::xrgb, 0xffffffff).bytes);
static_assert(!validate(buffer{0xfffffffcu, 4, 1, 2}, format::xrgb, 256).bytes);
static_assert(!validate(buffer{0, 0xfffffffcu, 1, 2}, format::xrgb, 256).bytes);
static_assert(!validate(buffer{0, 0, 0x40000001, 1}, format::xrgb, 256).bytes);
static_assert(!validate(buffer{0, 4, 1, 0x40000001}, format::xrgb, 256).bytes);
constexpr auto large = validate(buffer{0, 0, 4096, 4096}, format::xrgb, 0x10000000);
static_assert(large.bytes == 64 * 1024 * 1024 && !large.can_snapshot());
static_assert(validate(buffer{0, 0, 4096, 2048}, format::xrgb, 0x10000000).can_snapshot());
static_assert(!validate(buffer{0, 0, 2, 2}, format::xrgb, 16, 0, 2).bytes);
constexpr auto cropped = validate(buffer{0, 0, 1920, 1080}, format::xbgr, 0x10000000, 1280, 720);
static_assert(cropped.width == 1280 && cropped.height == 720 && cropped.pitch == 7680);
static_assert(cropped.bytes == 719 * 7680 + 1280 * 4);

int main()
{
	const std::uint8_t pixels[] = {
		0, 255, 0, 0, 1, 0, 255, 0, 99, 99, 99, 99,
		2, 0, 0, 255, 3, 17, 34, 51
	};
	std::array<std::uint8_t, 24> result{};
	result.fill(77);
	assert(copy_bgra(padded, pixels, result, 2, 2, 12));
	const std::array<std::uint8_t, 24> expected = {
		0, 0, 255, 255, 0, 255, 0, 255, 77, 77, 77, 77,
		255, 0, 0, 255, 51, 34, 17, 255, 77, 77, 77, 77
	};
	assert(result == expected);
	const auto xbgr = validate(buffer{0, 12, 2, 2}, format::xbgr, 20);
	assert(copy_bgra(xbgr, pixels, result, 2, 2, 8));
	assert(result[0] == 255 && result[2] == 0 && result[3] == 255);
	assert(result[12] == 17 && result[13] == 34 && result[14] == 51 && result[15] == 255);
	std::array<std::uint8_t, 64> scaled{};
	assert(copy_bgra(padded, pixels, scaled, 4, 4, 16));
	for (unsigned row = 0; row < 4; ++row)
		for (unsigned column = 0; column < 4; ++column)
			for (unsigned channel = 0; channel < 4; ++channel)
				assert(scaled[row * 16 + column * 4 + channel] == expected[row / 2 * 12 + column / 2 * 4 + channel]);
	assert(copy_bgra(padded, pixels, result, 1, 1, 4));
	assert(result[0] == 51 && result[1] == 34 && result[2] == 17 && result[3] == 255);
	assert(!copy_bgra(padded, {pixels, 19}, result, 2, 2, 12));
	assert(!copy_bgra(padded, pixels, result, 2, 2, 7));
	assert(!copy_bgra(padded, pixels, result, 2, 3, 12));
	assert(!copy_bgra(padded, pixels, result, 0, 2, 8));
	assert(!copy_bgra(padded, pixels, result, 2, 2, 0));
	assert(!copy_bgra({}, pixels, result, 2, 2, 8));
}
"""


OVERLAY_DRIVER = r"""
#include "MTLOverlay.h"
#include <cassert>
#include <array>
#include <limits>

using namespace mtl::overlay;
static_assert(!vertex_count(3, true) && !vertex_count(2, false));
static_assert(vertex_count(8, true) == 12 && vertex_count(5, false) == 5);
static_assert(!vertex_count(max_vertices, true) && !vertex_count(~usz{}, false));
static_assert(vertex_count(max_vertices, false) == max_vertices);

int main()
{
	const viewport screen{{20, 10, 660, 370}, 1280, 720};
	assert((screen.scissor({1280, -5, -1, 730}) == screen.area));
	assert((screen.scissor({640, 360, 320, 180}) == areau{180, 100, 340, 190}));
	assert((screen.scissor({1, 1, 3, 3}) == areau{20, 10, 22, 12}));
	assert(!screen.scissor({1300, 0, 1500, 100}).width());
	assert(!screen.scissor({0, 0, std::numeric_limits<float>::infinity(), 100}).height());
	std::array<vertex, 8> points{{{0,0,0,0}, {1280,0,1,0}, {0,720,0,1}, {1280,720,1,1},
		{641,360,0,2}, {645,360,1,2}, {641,364,0,3}, {645,364,1,3}}};
	std::array<vertex, 12> output;
	assert(screen.convert(points, true, true, output));
	assert(output[0].x() == -1 && output[0].y() == 1 && output[5].x() == 1 && output[5].y() == -1);
	assert(output[2].y() == output[3].y() && output[4].x() == 1 && output[4].y() == 1);
	assert(output[6].x() > 0 && output[6].y() == 0 && output[6].w() == 2 && output[11].w() == 3);
	const float snapped = output[6].x();
	assert(screen.convert(points, false, false, std::span(output).first(8)) && output[4].x() < snapped);
	assert(!screen.convert(points, false, false, output));
	assert((!viewport{{}, 0, 0}.convert(points, true, false, output)));
	points[7].x() = std::numeric_limits<float>::quiet_NaN();
	assert(!screen.convert(points, true, false, output));
}
"""


SURFACE_DRIVER = r"""
#include "MTLSurface.h"
#include "Emu/RSX/Utils/color_utils.hpp"
#include <cassert>
#include <map>

using namespace mtl;
using color = rsx::surface_color_format;
using depth = rsx::surface_depth_format2;
constexpr u32 base = rsx::constants::local_mem_base;
constexpr surface_key first{base, 16, 3, 2, color::a8r8g8b8};
constexpr surface_key second{base + 32, 16, 3, 2, color::a8b8g8r8};
constexpr surface_key zeta{base + 64, 16, 3, 2, {}, depth::z24s8_uint};
constexpr surface_key z16{base + 64, 8, 3, 2, {}, depth::z16_uint};

static_assert(first.format() == pixel_format::bgra8 && second.format() == pixel_format::rgba8);
static_assert(map_format(color::x8r8g8b8_z8r8g8b8) == pixel_format::bgra8);
static_assert(map_format(color::x8r8g8b8_o8r8g8b8) == pixel_format::bgra8);
static_assert(map_format(color::x8b8g8r8_z8b8g8r8) == pixel_format::rgba8);
static_assert(map_format(color::x8b8g8r8_o8b8g8r8) == pixel_format::rgba8);
static_assert(map_format(color::r5g6b5) == pixel_format::invalid);
static_assert(map_format(color::w16z16y16x16) == pixel_format::invalid);
static_assert(map_format(depth::z16_float) == pixel_format::invalid);
static_assert(map_format(depth::z24s8_float) == pixel_format::invalid);
static_assert(zeta.format() == pixel_format::depth32_stencil8 && zeta.texture_bytes() == 48);
static_assert(z16.format() == pixel_format::depth32 && z16.texture_bytes() == 24);
static_assert(z16.guest_bpp() == 2 && z16.end() == base + 78 && z16.valid(78));
static_assert(first.end() == base + 28 && first.valid(28) && !first.valid(27));
static_assert(!surface_key{base, 16, 3, 2, first.color, zeta.depth}.valid(128));
static_assert(!surface_key{base - 4, 16, 3, 2, first.color}.valid(128));
static_assert(!surface_key{base + 2, 16, 3, 2, first.color}.valid(128));
static_assert(!surface_key{base, 8, 3, 2, first.color}.valid(128));
static_assert(!surface_key{base, 15, 3, 2, first.color}.valid(128));
static_assert(!surface_key{base, 16, 0, 2, first.color}.valid(128));
static_assert(!surface_key{base, 16, 3, 0, first.color}.valid(128));
static_assert(!surface_key{base, 16, 3, 4097, first.color}.valid(scanout::max_local_bytes));
static_assert(!surface_key{0xfffffffc, 0xfffffffc, 1, 2, first.color}.valid(scanout::max_local_bytes));

constexpr scanout::layout image{3, 2, 16, scanout::format::xrgb, 28};
static_assert(first.matches(base, image) && !first.matches(base + 4, image));
static_assert(!first.matches(base, {3, 2, 12, image.color, 24}));
static_assert(!first.matches(base, {2, 2, 16, image.color, 24}));
static_assert(!first.matches(base, {3, 1, 16, image.color, 12}));
static_assert(!first.matches(base, {3, 2, 16, scanout::format::xbgr, 28}));
static_assert(second.matches(second.address, {3, 2, 16, scanout::format::xbgr, 28}));
static_assert(!zeta.matches(zeta.address, image));

void test_scanout()
{
	std::array<u32, 7> words{1, 2, 3, 99, 4, 5, 6};
	const auto read = [&](u32 address, u32& pixel)
	{
		pixel = words.at((address - base) / 4);
		return true;
	};
	const auto tag = sample_color(base, first, read);
	assert(tag && *tag == (color_tag{1, 5, 6}));
	words[3] = 0;
	assert(tag == sample_color(base, image, read));
	words[5] = 0;
	assert(tag != sample_color(base, image, read));
	assert(!sample_color(base, image, [](u32 address, u32&) { return address != base + 24; }));
	assert(sample_color(base, surface_key{base, 4, 1, 1, first.color}, read) == (color_tag{1, 1, 1}));
	surface_contents contents{};
	contents.rgba[3] = 255;
	assert(!contents.direct_blit(image, 3, 2));
	contents.uniform = contents.defined = RSX_GCM_CLEAR_COLOR_RGBA_MASK;
	assert(contents.direct_blit(image, 3, 2));
	assert(!contents.direct_blit(image, 4, 2) && !contents.direct_blit(image, 3, 1));
	assert(!contents.direct_blit({3, 2, 16, scanout::format::xbgr, 28}, 3, 2));
	contents.rgba[3] = 0;
	assert(!contents.direct_blit(image, 3, 2));
}

void test_framebuffer()
{
	rsx::framebuffer_layout layout{};
	layout.width = 3;
	layout.height = 2;
	layout.color_format = first.color;
	layout.depth_format = zeta.depth;
	layout.target = rsx::surface_target::surface_b;
	layout.raster_type = rsx::surface_raster_type::linear;
	layout.color_addresses = {base, base + 32, base + 96, base + 128};
	layout.actual_color_pitch.fill(16);
	layout.zeta_address = zeta.address;
	layout.actual_zeta_pitch = 16;
	auto keys = attachments(layout);
	assert(!keys[0].address && keys[1].address == base + 32 && !keys[2].address && keys.back() == zeta);
	assert(can_bind(layout, keys, 1, 256) && can_bind(layout, keys, 4, 256));
	layout.target = rsx::surface_target::surfaces_a_b_c_d;
	keys = attachments(layout);
	assert(keys[0] == first && keys[3].address == base + 128);
	keys[1].address = base + 24;
	assert(!can_bind(layout, keys, 0, 256) && !can_bind(layout, keys, 1, 256));
	assert(can_bind(layout, keys, 2, 256));
	layout.raster_type = rsx::surface_raster_type::swizzle;
	assert(!can_bind(layout, keys, 2, 256));
	layout.raster_type = rsx::surface_raster_type::linear;
	layout.aa_mode = rsx::surface_antialiasing::diagonal_centered_2_samples;
	assert(!can_bind(layout, keys, 2, 256));
	const auto clipped = clear_region(layout, {1, 1, 4096, 4096});
	assert(clipped.x1 == 1 && clipped.y1 == 1 && clipped.x2 == 3 && clipped.y2 == 2);
	assert(!clear_region(layout, {3, 1, 4, 2}).x2 && !clear_region(layout, {0, 1, 3, 1}).y2);
}

void test_samples()
{
	using enum rsx::surface_antialiasing;
	rsx::framebuffer_layout layout{};
	layout.width = 3;
	layout.height = 2;
	layout.target = rsx::surface_target::surface_a;
	layout.raster_type = rsx::surface_raster_type::linear;
	layout.color_format = first.color;
	layout.color_addresses[0] = base;
	layout.actual_color_pitch[0] = 32;
	layout.depth_format = z16.depth;
	layout.zeta_address = base + 128;
	layout.actual_zeta_pitch = 16;
	layout.aa_factors[0] = 2;
	for (const auto mode : {diagonal_centered_2_samples, square_centered_4_samples, square_rotated_4_samples})
	{
		layout.aa_mode = mode;
		const u32 samples = mode == diagonal_centered_2_samples ? 2 : 4;
		layout.aa_factors[1] = samples / 2;
		auto keys = attachments(layout);
		const auto key = keys[0];
		assert(can_bind(layout, keys, 0, 256) && can_bind(layout, keys, 4, 256));
		assert(key.samples() == samples && key.texture_bytes() == samples * 24 && keys.back().texture_bytes() == samples * 24);
		const u32 bytes = 32 * (samples - 1) + 24;
		assert(key.end() == base + bytes && key.valid(bytes) && !key.valid(bytes - 1));
		assert(keys.back().end() == base + 128 + 16 * (samples - 1) + 12);
		assert(key != key.expanded() && key.expanded().end() == key.end() && key.expanded().samples() == 1);
		assert(!key.matches(base, {3, 2, 32, image.color, 44}));
		assert(key.matches(base, {6, samples, 32, image.color, bytes}));
		rsx::clear_state clear{};
		clear.color_mask = RSX_GCM_CLEAR_COLOR_RGBA_MASK;
		auto full = plan_clear(key, clear, true, {});
		assert(full && !plan_clear(key, clear, false, full->contents));
		keys.back().address = base + bytes - 2;
		assert(!can_bind(layout, keys, 0, 256));
		keys[0].pitch = 20;
		assert(!keys[0].valid(256));
		surface_cache<int> cache;
		cache.insert(key, 1, 32);
		cache.invalidate(base + bytes - 1, base + bytes);
		assert(!cache.find(key));
	}
	layout.aa_mode = static_cast<rsx::surface_antialiasing>(0xff);
	assert(!can_bind(layout, attachments(layout), 0, 256));
}

void test_cache()
{
	surface_cache<int> cache;
	const auto half = cache.byte_limit / 2;
	assert(!cache.insert(first, 1, 0) && !cache.insert(first, 1, cache.byte_limit + 1));
	assert(cache.insert(first, 1, half) && cache.insert(second, 2, half));
	assert(*cache.find(first) == 1);
	assert(cache.insert(zeta, 3, half));
	assert(!cache.find(second) && cache.find(first) && cache.find(zeta));
	assert(cache.overlaps(base + 27, 1) && cache.overlaps(base + 63, 2));
	assert(!cache.overlaps(base + 28, 36) && !cache.overlaps(base - 8, 8));
	cache.invalidate(base, first.end(), &first);
	assert(cache.find(first));
	for (const auto& changed : {surface_key{base, 12, 3, 2, first.color}, surface_key{base, 16, 2, 2, first.color},
		surface_key{base, 16, 3, 1, first.color}, surface_key{base, 16, 3, 2, color::x8r8g8b8_o8r8g8b8}})
	{
		assert(!cache.find(changed));
		cache.invalidate(base, changed.end(), &changed);
		assert(!cache.find(first) && cache.find(zeta));
		cache.insert(first, 1, half);
	}
	cache.invalidate(base + 28, base + 64);
	assert(cache.find(first) && cache.find(zeta));
	cache.invalidate(base + 27, base + 28);
	assert(!cache.find(first));
	cache.insert(z16, 4, half);
	assert(!cache.find(zeta) && *cache.find(z16) == 4);
	cache.invalidate(0, 1ull << 32);
	assert(!cache.find(z16));
	cache.insert(first, 1, half);
	cache.insert(second, 2, half);
	rsx::blit_dst_info dst{};
	dst.rsx_address = base;
	dst.bpp = 4;
	dst.pitch = 16;
	dst.clip_height = dst.clip_width = 1;
	dst.offset_y = 1;
	dst.offset_x = 3;
	cache.invalidate_blit(dst);
	assert(cache.find(first) && cache.find(second));
	dst.clip_width = 2;
	cache.invalidate_blit(dst);
	assert(cache.find(first) && !cache.find(second));
	dst.swizzled = true;
	cache.invalidate_blit(dst);
	assert(!cache.find(first));
	for (u32 index = 0; index <= cache.entry_limit; ++index)
		cache.insert({base + index * 32, 16, 3, 2, first.color}, index, 1);
	assert(!cache.find(first) && cache.find_if([](const auto& key) { return key.address == base + 32; }));
}

void test_clear()
{
	rsx::clear_state clear{};
	clear.mask = RSX_GCM_CLEAR_ANY_MASK;
	clear.color_mask = RSX_GCM_CLEAR_COLOR_RGBA_MASK;
	clear.color_r = 10;
	clear.color_g = 20;
	clear.color_b = 30;
	clear.color_a = 40;
	clear.depth_value = .375f;
	clear.stencil_write_mask = 255;
	clear.stencil_value = 0xab;
	const auto initial = plan_clear(first, clear, true, {});
	const auto initial_ds = plan_clear(zeta, clear, true, {});
	assert(initial && initial->contents.rgba[2] == 30 && initial->contents.uniform == 0xf0);
	assert(initial_ds && initial_ds->contents.stencil == 0xab && initial_ds->contents.depth == .375f);
	assert(!plan_clear(first, clear, false, {}) && !plan_clear(zeta, clear, false, {}));
	clear.color_r = 1;
	clear.color_g = 2;
	clear.color_b = 3;
	clear.color_a = 4;
	clear.stencil_value = 0x12;
	clear.depth_value = .75f;
	for (u32 bits = 0; bits < 256; ++bits)
	{
		clear.mask = bits;
		clear.color_mask = bits & 0xf0;
		const auto result = plan_clear(first, clear, true, initial->contents);
		const auto combined = plan_clear(zeta, clear, true, initial_ds->contents);
		assert(result && result->mask == (bits & 0xf0));
		assert(combined && combined->mask == (bits & 3));
		assert(combined->contents.depth == ((bits & 1) ? .75f : .375f));
		assert(combined->contents.stencil == ((bits & 2) ? 0x12 : 0xab));
		assert(plan_clear(z16, clear, true, {})->mask == (bits & 1));
		for (u32 channel = 0; channel < 4; ++channel)
			assert(result->contents.rgba[channel] == (channel + 1) * ((bits & (16 << channel)) ? 1 : 10));
	}
	clear.mask = 3;
	clear.stencil_write_mask = 0x0f;
	assert(!plan_clear(zeta, clear, true, {}));
	assert(plan_clear(zeta, clear, true, initial_ds->contents)->contents.stencil == 0xa2);
	clear.stencil_write_mask = 0;
	assert(plan_clear(zeta, clear, true, initial_ds->contents)->mask == 1);
	const auto partial = plan_clear(zeta, clear, false, initial_ds->contents);
	assert(partial && partial->contents.uniform == 2);
	clear.mask = 2;
	clear.stencil_write_mask = 255;
	assert(!plan_clear(zeta, clear, false, partial->contents));
	clear.color_mask = 0x70;
	const auto rgb_only = plan_clear(first, clear, true, {});
	assert(rgb_only && rgb_only->contents.defined == 0x70 && !rgb_only->contents.direct_blit(image, 3, 2));
	const auto rgb = plan_clear(first, clear, false, initial->contents);
	assert(rgb && rgb->contents.uniform == 0x80 && rgb->contents.rgba[3] == 40);
	assert(plan_clear(first, clear, false, rgb_only->contents)->contents.uniform == 0x70);
	assert(plan_clear({base, 16, 3, 2, color::x8b8g8r8_o8b8g8r8}, clear, true, {})->contents.rgba[3] == 255);
	assert(plan_clear({base, 16, 3, 2, color::x8r8g8b8_z8r8g8b8}, clear, true, {})->contents.rgba[3] == 0);
	clear.color_mask = 0x10;
	assert(!plan_clear(first, clear, true, {}));
	assert(!plan_clear(first, clear, true, rgb->contents));
	rsx::get_abgr8_clear_color(clear.color_r, clear.color_g, clear.color_b, clear.color_a);
	clear.color_mask = rsx::get_abgr8_clearmask(clear.color_mask);
	const auto abgr = plan_clear(second, clear, true, initial->contents);
	assert(abgr && abgr->mask == 0x40 && abgr->contents.rgba == (std::array<u8, 4>{10, 20, 1, 40}));
	clear.mask = 1;
	const auto depth_only = plan_clear(zeta, clear, true, {});
	assert(depth_only && depth_only->contents.defined == 1);
	clear.mask = 2;
	assert(!plan_clear(zeta, clear, false, depth_only->contents));
	assert(plan_clear(zeta, clear, true, depth_only->contents)->contents.defined == 3);
}

int main()
{
	test_scanout();
	test_framebuffer();
	test_samples();
	test_cache();
	test_clear();
	std::map<pipeline_key, int> pipelines;
	pipeline_key key{};
	pipelines[key]++;
	key.vertex_shader = 1;
	pipelines[key]++;
	key.fragment_shader = 2;
	pipelines[key]++;
	key.colors[1] = first.format();
	pipelines[key]++;
	key.depth = zeta.format();
	pipelines[key]++;
	key.blend.enabled = true;
	pipelines[key]++;
	key.blend.src_alpha = rsx::blend_factor::one;
	pipelines[key]++;
	key.depth_stencil.write = true;
	pipelines[key]++;
	key.depth_stencil.compare = rsx::comparison_function::less;
	pipelines[key]++;
	key.vertex_inputs = 0x81;
	pipelines[key]++;
	key.cull = rsx::cull_face::back;
	pipelines[key]++;
	key.winding = rsx::front_face::cw;
	pipelines[key]++;
	key.color_mask = RSX_GCM_CLEAR_COLOR_RGB_MASK;
	pipelines[key]++;
	key.samples = 2;
	pipelines[key]++;
	key.samples = 4;
	pipelines[key]++;
	assert(pipelines.size() == 15 && pipelines[key] == 1);
}
"""


DRAW_DRIVER = r"""
#include "MTLDraw.h"
#include <cassert>
#include <cstdlib>

namespace utils { u64 _get_main_tid() { return 0; } }
namespace logs { registerer::registerer(channel&) {} }
namespace fmt { [[noreturn]] void raw_verify_error(std::source_location, const char8_t*, usz) { std::abort(); } }

using namespace mtl;
using namespace mtl::draw;
using enum rsx::primitive_type;
using enum rsx::vertex_base_type;

static_assert(vertex_size(f, 3) == 12 && vertex_size(f, 4) == 16 && vertex_size(sf, 3) == 6);
static_assert(vertex_size(s1, 4) == 8 && vertex_size(s32k, 1) == 2 && vertex_size(ub, 3) == 3);
static_assert(vertex_size(ub256, 4) == 4 && !vertex_size(ub256, 3) && !vertex_size(cmp, 1));
static_assert(!vertex_size(f, 0) && !vertex_size(f, 5) && !vertex_size(static_cast<rsx::vertex_base_type>(9), 2));
static_assert(element_count(triangles, 6) == 6 && element_count(triangle_strip, 4) == 4);
static_assert(element_count(triangle_fan, 5) == 9 && element_count(quads, 8) == 12);
static_assert(!element_count(triangles, 4) && !element_count(triangle_fan, 2) && !element_count(quads, 6));
static_assert(!element_count(polygon, 4) && !element_count(lines, 6) && !element_count(triangle_strip, max_elements + 1));
constexpr auto region = local_stream(100, 8, {3, 3}, 16, 12);
static_assert(region.address == rsx::constants::local_mem_base + 56 && region.bytes == 44);
static_assert(!local_stream(99, 8, {3, 3}, 16, 12).bytes);
static_assert(local_stream(100, 88, {100, 12}, 0, 12).bytes == 12);
static_assert(!local_stream(100, 0, {0, 1}, 2, 4).bytes && !local_stream(100, 0, {0, 0}, 4, 4).bytes);
static_assert(!local_stream(100, ~0u, {1, 2}, 4, 4).bytes && !local_stream(100, 0, {0x40000000, 1}, 4, 4).bytes);
static_assert(!local_stream(~0u, 0, {0, 1}, 4, 4).bytes && !local_stream(100, 0, {0, max_elements + 1}, 0, 4).bytes);

void test_indices()
{
	std::array<u32, 12> indices{};
	auto vertices = make_indices(quads, {7, 8}, {}, 0, 9, indices);
	assert(vertices.first == 7 && vertices.count == 8);
	assert((indices == std::array<u32, 12>{0,1,2,2,3,0,4,5,6,6,7,4}));
	const u8 fan[] = {1,5, 1,7, 1,2, 1,3, 1,5};
	std::array<u32, 9> expanded{};
	vertices = make_indices(triangle_fan, {17, 5}, fan, 2, 4, expanded);
	assert(vertices.first == 262 && vertices.count == 6);
	assert((expanded == std::array<u32, 9>{3,5,0,3,0,1,3,1,3}));
	assert(!make_indices(triangle_fan, {0, 5}, {fan, 9}, 2, 0, expanded).count);
	assert(!make_indices(triangle_fan, {0, 5}, fan, 2, 0, indices).count);
	assert(!make_indices(triangle_fan, {0, 5}, fan, 1, 0, expanded).count);
	u8 big[] = {0,1,2,0, 0,1,2,2, 0,1,2,1};
	std::array<u32, 3> list{};
	vertices = make_indices(triangles, {0, 3}, big, 4, 0xfffff, list);
	assert(vertices.first == 0x101ff && vertices.count == 3 && (list == std::array<u32, 3>{0,2,1}));
	vertices = make_indices(triangle_strip, {0, 3}, big, 4, 0, list);
	assert(vertices.first == 0x10200 && vertices.count == 3 && (list == std::array<u32, 3>{0,2,1}));
	assert(!make_indices(triangles, {0, 3}, big, 4, 0xfffff - 0x10200, list).count);
	big[4] = 1;
	assert(!make_indices(triangles, {0, 3}, big, 4, 0, list).count);
	const u8 sparse[] = {0,0, 0x80,0, 0,1};
	assert(!make_indices(triangle_strip, {0, 3}, sparse, 2, 0, list).count);
}

void test_attributes()
{
	const u8 positions[] = {0x3f,0x80,0,0, 0xc0,0,0,0, 99,99,99,99, 0x40,0x40,0,0, 0x3f,0,0,0};
	const u8 colors[] = {255, 127, 0, 64};
	std::array<attribute, 4> packed{};
	assert(unpack_stream(f, 2, 12, positions, packed, 2, 0));
	assert(unpack_stream(ub, 4, 0, colors, packed, 2, 1));
	assert((packed[0] == attribute{1,-2,0,1}) && (packed[2] == attribute{3,.5f,0,1}));
	assert((packed[1] == attribute{1,127.f / 255,0,64.f / 255}) && packed[1] == packed[3]);
	assert(!unpack_stream(f, 2, 12, {positions, 19}, packed, 2, 0));
	assert(!unpack_stream(f, 2, 4, positions, packed, 2, 0));
	assert(!unpack_stream(f, 2, 12, positions, packed, 2, 2));
	assert(!unpack_stream(ub, 0, 0, colors, packed, 0, 0));
	assert(!unpack_stream(cmp, 1, 0, colors, packed, 1, 0));
	const u8 halves[] = {0x3c,0, 0xc0,0, 0x38,0};
	assert(unpack_stream(sf, 3, 0, halves, packed, 1, 0) && (packed[3] == attribute{1,-2,.5f,1}));
	const u8 shorts[] = {0x80,0, 0x7f,0xff};
	assert(unpack_stream(s1, 2, 0, shorts, packed, 1, 0) && (packed[1] == attribute{-1,1,0.5f / 32767.5f,1}));
	assert(unpack_stream(s32k, 2, 0, shorts, packed, 1, 0) && (packed[2] == attribute{-32768,32767,0,1}));
	assert(unpack_stream(ub256, 4, 0, colors, packed, 1, 0) && (packed[0] == attribute{255,127,0,64}));
}

void setup_registers(rsx::rsx_state& regs)
{
	auto& raw = regs.registers;
	raw[NV4097_SET_FRONT_POLYGON_MODE] = raw[NV4097_SET_BACK_POLYGON_MODE] = CELL_GCM_POLYGON_MODE_FILL;
	raw[NV4097_SET_SURFACE_FORMAT] = CELL_GCM_SURFACE_A8R8G8B8;
	raw[NV4097_SET_ZMIN_MAX_CONTROL] = 1;
	raw[NV4097_SET_CLIP_MAX] = 0x3f800000;
	raw[NV4097_SET_ANTI_ALIASING_CONTROL] = 0xffff0000;
	raw[NV4097_SET_FRONT_FACE] = CELL_GCM_CCW;
	raw[NV4097_SET_ALPHA_FUNC] = CELL_GCM_ALWAYS;
	raw[NV4097_SET_COLOR_MASK] = 0x1010101;
	raw[NV4097_SET_SHADE_MODE] = CELL_GCM_SMOOTH;
}

void test_register_gate()
{
	rsx::rsx_state regs;
	setup_registers(regs);
	auto& raw = regs.registers;
	pipeline_key key{};
	assert(configure_state(regs, key) && key.winding == rsx::front_face::ccw && key.color_mask == 0xf0);
	for (u32 count : {2, 3, 4})
	{
		key.samples = count;
		raw[NV4097_SET_SURFACE_FORMAT] = CELL_GCM_SURFACE_A8R8G8B8 | ((count == 2 ? CELL_GCM_SURFACE_DIAGONAL_CENTERED_2 : CELL_GCM_SURFACE_SQUARE_ROTATED_4) << 12);
		assert(!configure_state(regs, key));
		for (u32 control : {0xffff0001u, 0xffff0011u, 0xffff0101u, 0x7fff0001u})
		{
			raw[NV4097_SET_ANTI_ALIASING_CONTROL] = control;
			assert(configure_state(regs, key) == (count != 3 && control == 0xffff0001u));
		}
		raw[NV4097_SET_ANTI_ALIASING_CONTROL] = 0xffff0000;
	}
	key.samples = 1;
	assert(!configure_state(regs, key));
	raw[NV4097_SET_SURFACE_FORMAT] = CELL_GCM_SURFACE_A8R8G8B8;
	rsx::framebuffer_layout layout{};
	layout.target = rsx::surface_target::surface_a;
	layout.raster_type = rsx::surface_raster_type::linear;
	layout.color_format = rsx::surface_color_format::a8r8g8b8;
	layout.color_addresses[0] = 0x200100;
	layout.actual_color_pitch[0] = 256;
	layout.width = layout.height = 64;
	assert(!can_bind(layout, framebuffer_keys(layout, regs), 0, 65536));
	raw[NV4097_SET_CONTEXT_DMA_COLOR_A] = CELL_GCM_CONTEXT_DMA_MEMORY_HOST_BUFFER;
	raw[NV4097_SET_SURFACE_COLOR_AOFFSET] = 0x100;
	const auto host = framebuffer_keys(layout, regs);
	assert(host[0].io == 0x100 && can_bind(layout, host, 0, 65536));
	raw[NV4097_SET_CONTEXT_DMA_COLOR_A] = CELL_GCM_LOCATION_MAIN;
	assert(host == framebuffer_keys(layout, regs));
	raw[NV4097_SET_SURFACE_COLOR_AOFFSET] += 4;
	assert(!can_bind(layout, framebuffer_keys(layout, regs), 0, 65536));
	for (u32 reg : {NV4097_SET_DITHER_ENABLE, NV4097_SET_STENCIL_TEST_ENABLE, NV4097_SET_DEPTH_BOUNDS_TEST_ENABLE,
		NV4097_SET_LOGIC_OP_ENABLE, NV4097_SET_POLY_OFFSET_FILL_ENABLE, NV4097_SET_DEPTH_TEST_ENABLE})
	{
		raw[reg] = 1;
		assert(!configure_state(regs, key));
		raw[reg] = 0;
	}
	for (u32 reg : {NV4097_SET_FRONT_FACE, NV4097_SET_ALPHA_FUNC, NV4097_SET_CLIP_MAX, NV4097_SET_COLOR_MASK,
		NV4097_SET_BACK_POLYGON_MODE, NV4097_SET_ZMIN_MAX_CONTROL, NV4097_SET_SHADE_MODE, NV4097_SET_ANTI_ALIASING_CONTROL})
	{
		const auto saved = std::exchange(raw[reg], ~0u);
		assert(!configure_state(regs, key));
		raw[reg] = saved;
	}
	key = {};
	key.depth = pixel_format::depth32_stencil8;
	raw[NV4097_SET_CULL_FACE_ENABLE] = raw[NV4097_SET_DEPTH_TEST_ENABLE] = raw[NV4097_SET_DEPTH_MASK] = 1;
	raw[NV4097_SET_CULL_FACE] = CELL_GCM_BACK;
	raw[NV4097_SET_DEPTH_FUNC] = CELL_GCM_LEQUAL;
	raw[NV4097_SET_COLOR_MASK] = 0x10001;
	raw[NV4097_SET_BLEND_ENABLE] = 1;
	raw[NV4097_SET_BLEND_EQUATION] = 0x80068006;
	raw[NV4097_SET_BLEND_FUNC_SFACTOR] = 0x00010302;
	raw[NV4097_SET_BLEND_FUNC_DFACTOR] = 0x03030303;
	assert(configure_state(regs, key) && key.color_mask == 0x50 && key.cull == rsx::cull_face::back);
	assert(key.depth_stencil.write && key.depth_stencil.compare == rsx::comparison_function::less_or_equal && key.blend.enabled);
	raw[NV4097_SET_CULL_FACE] = CELL_GCM_FRONT_AND_BACK;
	assert(!configure_state(regs, key));
	raw[NV4097_SET_CULL_FACE] = CELL_GCM_FRONT;
	raw[NV4097_SET_DEPTH_FUNC] = ~0u;
	assert(!configure_state(regs, key));
}

void test_output_gate()
{
	rsx::rsx_state regs;
	setup_registers(regs);
	auto& raw = regs.registers;
	pipeline_key key{};
	raw[NV4097_SET_ALPHA_TEST_ENABLE] = 1;
	raw[NV4097_SET_ALPHA_REF] = 0x12345680;
	for (u32 format : {CELL_GCM_SURFACE_A8R8G8B8, CELL_GCM_SURFACE_A8B8G8R8})
	{
		raw[NV4097_SET_SURFACE_FORMAT] = format;
		for (u32 func = 0; func < 8; ++func)
		{
			raw[NV4097_SET_ALPHA_FUNC] = func;
			assert(configure_state(regs, key, true));
			const auto& alpha = key.depth_stencil.alpha;
			assert(alpha.enabled && alpha.round_output && alpha.reference == 128 && regs.alpha_ref() == 128.f / 255.f);
			assert(alpha.func == static_cast<rsx::comparison_function>(CELL_GCM_NEVER + func));
			raw[NV4097_SET_ALPHA_FUNC] |= CELL_GCM_NEVER;
			assert(configure_state(regs, key) && !alpha.round_output);
		}
	}
	raw[NV4097_SET_SURFACE_FORMAT] = CELL_GCM_SURFACE_F_W16Z16Y16X16;
	assert(!configure_state(regs, key));
	raw[NV4097_SET_SURFACE_FORMAT] = CELL_GCM_SURFACE_A8R8G8B8;
	raw[NV4097_SET_STENCIL_TEST_ENABLE] = raw[NV4097_SET_DEPTH_MASK] = 1;
	raw[NV4097_SET_STENCIL_FUNC_REF] = 0x123;
	raw[NV4097_SET_STENCIL_FUNC_MASK] = 0x1f0;
	raw[NV4097_SET_STENCIL_MASK] = 0x10f;
	raw[NV4097_SET_BACK_STENCIL_FUNC] = ~0u;
	assert(!configure_state(regs, key));
	key.depth = pixel_format::depth32;
	assert(!configure_state(regs, key));
	key.depth = pixel_format::depth32_stencil8;
	const auto& tests = key.depth_stencil;
	const u32 ops[] = {CELL_GCM_KEEP, CELL_GCM_ZERO, CELL_GCM_REPLACE, CELL_GCM_INCR, CELL_GCM_DECR, CELL_GCM_INVERT, CELL_GCM_INCR_WRAP, CELL_GCM_DECR_WRAP};
	for (u32 index = 0; index < 8; ++index)
	{
		raw[NV4097_SET_STENCIL_FUNC] = CELL_GCM_NEVER + index;
		raw[NV4097_SET_STENCIL_OP_FAIL] = ops[index];
		raw[NV4097_SET_STENCIL_OP_ZFAIL] = ops[(index + 1) % 8];
		raw[NV4097_SET_STENCIL_OP_ZPASS] = ops[(index + 2) % 8];
		assert(configure_state(regs, key) && tests.stencil_test && !tests.two_sided && tests.front == tests.back);
		assert(!tests.depth_test && !tests.write && tests.compare == rsx::comparison_function::always);
		assert(tests.front.func == regs.stencil_func() && tests.front.ref == 0x23 && tests.front.read_mask == 0xf0 && tests.front.write_mask == 0x0f);
		assert(tests.front.fail == regs.stencil_op_fail() && tests.front.zfail == regs.stencil_op_zfail() && tests.front.zpass == regs.stencil_op_zpass());
	}
	raw[NV4097_SET_TWO_SIDED_STENCIL_TEST_ENABLE] = 1;
	assert(!configure_state(regs, key));
	raw[NV4097_SET_BACK_STENCIL_FUNC] = CELL_GCM_GREATER;
	raw[NV4097_SET_BACK_STENCIL_FUNC_REF] = 0x1cc;
	raw[NV4097_SET_BACK_STENCIL_FUNC_MASK] = 0x5a;
	raw[NV4097_SET_BACK_STENCIL_MASK] = 0x81;
	raw[NV4097_SET_BACK_STENCIL_OP_FAIL] = CELL_GCM_REPLACE;
	raw[NV4097_SET_BACK_STENCIL_OP_ZFAIL] = CELL_GCM_INCR_WRAP;
	raw[NV4097_SET_BACK_STENCIL_OP_ZPASS] = CELL_GCM_INVERT;
	assert(configure_state(regs, key) && tests.two_sided && tests.front != tests.back);
	assert(tests.back.func == rsx::comparison_function::greater && tests.back.ref == 0xcc && tests.back.read_mask == 0x5a && tests.back.write_mask == 0x81);
	assert(tests.back.fail == rsx::stencil_op::replace && tests.back.zfail == rsx::stencil_op::incr_wrap && tests.back.zpass == rsx::stencil_op::invert);
	surface_contents color{0xf0, 0xf0}, depth{1, 1};
	assert(!can_load(key, color, nullptr) && !can_load(key, color, &depth));
	depth.defined = depth.uniform = RSX_GCM_CLEAR_STENCIL_BIT;
	assert(can_load(key, color, &depth));
	raw[NV4097_SET_DEPTH_TEST_ENABLE] = 1;
	raw[NV4097_SET_DEPTH_FUNC] = CELL_GCM_LESS;
	assert(configure_state(regs, key) && tests.depth_test && tests.write && !can_load(key, color, &depth));
	depth.defined = depth.uniform = RSX_GCM_CLEAR_DEPTH_STENCIL_MASK;
	assert(can_load(key, color, &depth));
	raw[NV4097_SET_ALPHA_FUNC] = CELL_GCM_NEVER;
	assert(configure_state(regs, key));
	mark_written(key, color, &depth);
	assert(color.uniform == 0xf0 && depth.uniform == 3);
	raw[NV4097_SET_ALPHA_FUNC] = CELL_GCM_ALWAYS;
	for (u32 reg : {NV4097_SET_ALPHA_TEST_ENABLE, NV4097_SET_STENCIL_TEST_ENABLE, NV4097_SET_TWO_SIDED_STENCIL_TEST_ENABLE,
		NV4097_SET_ALPHA_FUNC, NV4097_SET_STENCIL_FUNC, NV4097_SET_BACK_STENCIL_FUNC, NV4097_SET_STENCIL_OP_FAIL,
		NV4097_SET_STENCIL_OP_ZFAIL, NV4097_SET_STENCIL_OP_ZPASS, NV4097_SET_BACK_STENCIL_OP_FAIL,
		NV4097_SET_BACK_STENCIL_OP_ZFAIL, NV4097_SET_BACK_STENCIL_OP_ZPASS, NV4097_SET_DITHER_ENABLE})
	{
		const auto saved = std::exchange(raw[reg], ~0u);
		assert(!configure_state(regs, key));
		raw[reg] = saved;
	}
	assert(configure_state(regs, key));
	const auto separate = [&](depth_key changed)
	{
		auto other = key;
		other.depth_stencil = changed;
		assert((changed < tests || tests < changed) && (other < key || key < other));
	};
	auto changed = tests;
	changed.alpha.enabled = false; separate(changed);
	changed = tests; changed.alpha.reference++; separate(changed);
	changed = tests; changed.alpha.func = rsx::comparison_function::less; separate(changed);
	changed = tests; changed.alpha.round_output = true; separate(changed);
	changed = tests; changed.depth_test = false; separate(changed);
	changed = tests; changed.stencil_test = false; separate(changed);
	changed = tests; changed.two_sided = false; separate(changed);
	for (auto member : {&depth_key::front, &depth_key::back})
	{
		changed = tests; (changed.*member).ref++; separate(changed);
		changed = tests; (changed.*member).read_mask++; separate(changed);
		changed = tests; (changed.*member).write_mask++; separate(changed);
		changed = tests; (changed.*member).func = rsx::comparison_function::equal; separate(changed);
		for (auto op : {&stencil_face::fail, &stencil_face::zfail, &stencil_face::zpass})
		{
			changed = tests; (changed.*member).*op = rsx::stencil_op::decr; separate(changed);
		}
	}
	raw[NV4097_SET_DEPTH_MASK] = raw[NV4097_SET_STENCIL_MASK] = 0;
	raw[NV4097_SET_BACK_STENCIL_OP_FAIL] = raw[NV4097_SET_BACK_STENCIL_OP_ZFAIL] = raw[NV4097_SET_BACK_STENCIL_OP_ZPASS] = CELL_GCM_KEEP;
	assert(configure_state(regs, key));
	mark_written(key, color, &depth);
	assert(depth.uniform == 3);
	raw[NV4097_SET_BACK_STENCIL_OP_ZFAIL] = CELL_GCM_ZERO;
	assert(configure_state(regs, key));
	mark_written(key, color, &depth);
	assert(depth.uniform == 1 && depth.defined == 3);
	rsx::clear_state clear{};
	clear.mask = RSX_GCM_CLEAR_STENCIL_BIT;
	clear.stencil_write_mask = 0x0f;
	const surface_key target{rsx::constants::local_mem_base, 16, 4, 1, {}, rsx::surface_depth_format2::z24s8_uint};
	assert(!plan_clear(target, clear, true, depth));
	clear.stencil_write_mask = 0xff;
	assert(plan_clear(target, clear, true, depth)->contents.uniform == 3);
	raw[NV4097_SET_TWO_SIDED_STENCIL_TEST_ENABLE] = 0;
	raw[NV4097_SET_STENCIL_MASK] = raw[NV4097_SET_DEPTH_MASK] = 1;
	assert(configure_state(regs, key));
	depth.uniform = 3;
	mark_written(key, color, &depth);
	assert(!depth.uniform && depth.defined == 3);
	raw[NV4097_SET_ALPHA_TEST_ENABLE] = raw[NV4097_SET_STENCIL_TEST_ENABLE] = 0;
	assert(configure_state(regs, key) && !tests.stencil_test && !tests.alpha.enabled && tests.front == stencil_face{});
	key.depth = pixel_format::bgra8;
	assert(!configure_state(regs, key));
}

void test_state()
{
	assert(decode_blend(0, ~0u, ~0u, ~0u) == blend_key{});
	const auto alpha = decode_blend(1, 0x80068006, 0x00010302, 0x03030303);
	assert(alpha && alpha->enabled && alpha->src_rgb == rsx::blend_factor::src_alpha && alpha->src_alpha == rsx::blend_factor::one);
	assert(!decode_blend(2, 0x80068006, 0, 0) && !decode_blend(1, 0x8006800a, 0, 0));
	assert(!decode_blend(1, 0x80068006, 0x03040001, 0) && !decode_blend(1, 0x80068006, 0, ~0u));
	pipeline_key key{};
	key.color_mask = RSX_GCM_CLEAR_RED_BIT;
	surface_contents color{}, depth{};
	assert(!can_load(key, color, nullptr));
	color.uniform = color.defined = RSX_GCM_CLEAR_COLOR_RGB_MASK;
	assert(can_load(key, color, nullptr));
	key.color_mask |= RSX_GCM_CLEAR_ALPHA_BIT;
	assert(!can_load(key, color, nullptr));
	color.uniform = color.defined = RSX_GCM_CLEAR_COLOR_RGBA_MASK;
	key.depth = pixel_format::depth32_stencil8;
	key.depth_stencil.depth_test = true;
	assert(!can_load(key, color, nullptr) && !can_load(key, color, &depth));
	depth.uniform = depth.defined = RSX_GCM_CLEAR_DEPTH_STENCIL_MASK;
	assert(can_load(key, color, &depth));
	mark_written(key, color, &depth);
	assert(color.defined == 0xf0 && color.uniform == 0x60 && depth.uniform == 3);
	key.depth_stencil.write = true;
	mark_written(key, color, &depth);
	assert(depth.uniform == RSX_GCM_CLEAR_STENCIL_BIT && depth.defined == 3);
	rsx::clear_state clear{};
	clear.color_mask = RSX_GCM_CLEAR_GREEN_BIT;
	const surface_key target{rsx::constants::local_mem_base, 16, 4, 1, rsx::surface_color_format::a8r8g8b8};
	assert(!plan_clear(target, clear, true, color));
	clear.color_mask = RSX_GCM_CLEAR_COLOR_RGBA_MASK;
	assert(plan_clear(target, clear, true, color)->contents.uniform == 0xf0);
}

int main()
{
	test_indices();
	test_attributes();
	test_register_gate();
	test_output_gate();
	test_state();
}
"""


TRANSFER_DRIVER = r"""
#include "MTLTransfer.h"
#include <cassert>
#include <limits>

using namespace mtl;
using namespace mtl::transfer;
using namespace rsx::blit_engine;
using color = rsx::surface_color_format;
constexpr u32 base = rsx::constants::local_mem_base;
constexpr surface_key input{base, 16, 3, 2, color::a8r8g8b8};
constexpr auto full = writeback(input, 0, 1ull << 32, 28);
static_assert(full && full->source == input && full->destination == input && full->valid(28));
static_assert(!writeback(input, base + 1, input.end(), 28) && !writeback(input, base, input.end() - 1, 28));
static_assert(!writeback(input, base, input.end(), 27));
static_assert(!writeback({base, 16, 3, 2, {}, rsx::surface_depth_format2::z24s8_uint}, 0, 1ull << 32, 28));
static_assert(!color_surface({base, 16384, 4096, 2049, input.color}, scanout::max_local_bytes));
static_assert(staging_pitch(input) == 256 && staging_pitch({base, 260, 65, 1, input.color}) == 512);
static_assert(!readable({RSX_GCM_CLEAR_COLOR_RGB_MASK}) && readable({RSX_GCM_CLEAR_COLOR_RGBA_MASK}));

constexpr auto pixels = []
{
	std::array<u8, 268> data{};
	for (u32 row = 0; row < 2; ++row)
	for (u32 column = 0; column < 3; ++column)
	for (u32 channel = 0; channel < 4; ++channel)
		data[row * 256 + column * 4 + channel] = row * 12 + column * 4 + channel;
	return data;
}();

void test_writeback()
{
	constexpr surface_key msaa{base, 12, 1, 1, input.color, {}, rsx::surface_antialiasing::square_rotated_4_samples};
	constexpr auto resolved = writeback(msaa, base, base + 20, 20);
	static_assert(resolved && resolved->source == msaa.expanded() && resolved->destination == msaa.expanded());
	static_assert(!color_surface(msaa, 20) && !writeback(msaa, base, base + 19, 20));
	std::array<u8, 16> samples{};
	assert(pack(*resolved, pixels, samples));
	assert((samples == std::array<u8, 16>{3,2,1,0, 7,6,5,4, 15,14,13,12, 19,18,17,16}));
	constexpr surface_key main{0x201000, 16, 3, 2, input.color, {}, rsx::surface_antialiasing::center_1_sample, 0x1000};
	static_assert(writeback(main, 0, main.end(), 0) && !writeback(main, 0, main.end() - 1, 0));
	static_assert(!main.matches(main.address, {3, 2, 16, scanout::format::xrgb, 28}));
	static_assert(!surface_key{0x201000, 32, 3, 2, input.color, {}, msaa.aa, 0x1000}.valid(256));
	static_assert(!surface_key{0x201000, 16, 3, 2, {}, rsx::surface_depth_format2::z16_uint, main.aa, 0x1000}.valid(256));
	std::array<u8, 28> memory;
	memory.fill(0xaa);
	const auto read = [&](u32 address, u8* data, u32 size)
	{
		assert(address >= base && address - base + size <= memory.size());
		std::memcpy(data, memory.data() + address - base, size);
		return true;
	};
	std::array<u8, 24> original{}, output{};
	assert(copy_rows(input, original, read) && unchanged(input, original, read));
	memory[13] = 0;
	assert(unchanged(input, original, read));
	memory[5] = 0;
	assert(!unchanged(input, original, read));
	assert(!unchanged(input, std::span(original).first(23), read));
	assert(!unchanged(input, original, [](u32, u8*, u32) { return false; }));
	assert(!pack(*full, std::span(pixels).first(267), output) && !pack(*full, pixels, std::span(output).first(23)));
	for (auto format : {color::a8r8g8b8, color::a8b8g8r8, color::x8r8g8b8_o8r8g8b8, color::x8b8g8r8_o8b8g8r8,
		color::x8r8g8b8_z8r8g8b8, color::x8b8g8r8_z8b8g8r8})
	{
		auto key = input;
		key.color = format;
		assert(pack(*writeback(key, base, key.end(), 28), pixels, output));
		const bool alpha = format == color::a8r8g8b8 || format == color::a8b8g8r8;
		const u8 fixed = format == color::x8r8g8b8_o8r8g8b8 || format == color::x8b8g8r8_o8b8g8r8 ? 255 : 0;
		for (u32 offset = 0; offset < output.size(); offset += 4)
		{
			assert(output[offset] == (alpha ? offset + 3 : fixed));
			assert(output[offset + 1] == offset + 2 && output[offset + 2] == offset + 1 && output[offset + 3] == offset);
		}
	}
	assert(pack(*full, pixels, output));
	assert(copy_rows(input, output, [&](u32 address, u8* data, u32 size)
	{
		assert(size == 12 && (address == base || address == base + 16));
		std::memcpy(memory.data() + address - base, data, size);
		return true;
	}));
	assert(unchanged(input, output, read) && memory[12] == 0xaa && memory[13] == 0 && memory[15] == 0xaa);
	u32 calls = 0;
	const auto fail = [&](u32, u8*, u32) { ++calls; return false; };
	assert(!copy_rows(input, std::span(output).first(23), fail) && calls == 0);
	assert(!copy_rows(input, output, fail) && calls == 1);
	auto tight = input;
	tight.pitch = 12;
	assert(copy_rows(tight, output, [](u32 address, u8*, u32 bytes) { return address == base && bytes == 24; }));
}

constexpr auto source = []
{
	rsx::blit_src_info src{};
	src.format = transfer_source_format::a8r8g8b8;
	src.origin = transfer_origin::center;
	src.width = 3;
	src.height = 2;
	src.pitch = 16;
	src.bpp = 4;
	src.dma = CELL_GCM_CONTEXT_DMA_MEMORY_FRAME_BUFFER;
	src.rsx_address = base;
	return src;
}();

constexpr auto destination = []
{
	rsx::blit_dst_info dst{};
	dst.format = transfer_destination_format::a8r8g8b8;
	dst.width = dst.clip_width = 6;
	dst.height = dst.clip_height = 4;
	dst.scale_x = dst.scale_y = 2;
	dst.pitch = 32;
	dst.bpp = 4;
	dst.offset_x = dst.offset_y = 1;
	dst.dma = CELL_GCM_CONTEXT_DMA_MEMORY_FRAME_BUFFER;
	dst.rsx_address = base + 32;
	return dst;
}();

void test_blit()
{
	constexpr auto scaled = blit(source, destination, 188);
	static_assert(scaled && scaled->source == input && scaled->destination.address == base + 68 && scaled->destination.end() == base + 188);
	static_assert(!blit(source, destination, 187) && scaled->needs_filter(true) && !scaled->needs_filter(false));
	std::array<u8, 96> output{};
	assert(pack(*scaled, pixels, output));
	for (u32 row = 0; row < 4; ++row)
	for (u32 column = 0; column < 6; ++column)
	for (u32 channel = 0; channel < 4; ++channel)
		assert(output[row * 24 + column * 4 + channel] == row / 2 * 12 + column / 2 * 4 + 3 - channel);
	auto dst = destination;
	dst.clip_x = 1;
	dst.clip_y = 2;
	dst.clip_width = 4;
	dst.clip_height = 1;
	const auto crop = blit(source, dst, 84);
	assert(crop && crop->destination.address == base + 68 && pack(*crop, pixels, output));
	assert(output[0] == 15 && output[4] == 19 && output[8] == 19 && output[12] == 23);
	dst.width = 3;
	dst.height = dst.clip_height = 1;
	dst.clip_y = 0;
	dst.clip_width = 2;
	dst.scale_x = 1;
	dst.scale_y = .5f;
	const auto shrink = blit(source, dst, 76);
	assert(shrink && pack(*shrink, pixels, output) && output[0] == 19 && output[4] == 23);
	dst.height = 2;
	dst.scale_y = 1;
	dst.clip_x = 0;
	auto src = source;
	src.origin = transfer_origin::corner;
	src.offset_x = src.offset_y = 1;
	const auto copy = blit(src, dst, 76);
	assert(copy && !copy->needs_filter(true) && pack(*copy, pixels, output) && output[0] == 19 && output[4] == 23);
	++src.offset_x;
	assert(!blit(src, dst, 76));

	for (u32 index = 0; index < 21; ++index)
	{
		src = source;
		dst = destination;
		switch (index)
		{
		case 0: src.format = transfer_source_format::r5g6b5; break;
		case 1: dst.format = transfer_destination_format::r5g6b5; break;
		case 2: src.dma = 0; break;
		case 3: dst.dma = 0; break;
		case 4: dst.swizzled = true; break;
		case 5: src.pitch = 8; break;
		case 6: dst.pitch = 24; break;
		case 7: src.rsx_address += 2; break;
		case 8: dst.rsx_address = 0xfffffffcu; break;
		case 9: dst.clip_width = 0; break;
		case 10: dst.clip_y = 1; break;
		case 11: dst.scale_y = -2; break;
		case 12: dst.scale_x = std::numeric_limits<float>::quiet_NaN(); break;
		case 13: dst.scale_y = std::numeric_limits<float>::infinity(); break;
		case 14: dst.width = 7; break;
		case 15: dst.rsx_address = base; dst.offset_y = 0; break;
		case 16: src.bpp = 2; break;
		case 17: dst.bpp = 2; break;
		case 18: src.origin = static_cast<transfer_origin>(0xff); break;
		case 19: src.offset_y = 1; break;
		case 20: dst.pitch = 0xfffffffcu; dst.offset_y = 65535; break;
		}
		assert(!blit(src, dst, scanout::max_local_bytes));
	}
}

int main()
{
	test_writeback();
	test_blit();
}
"""


TEXTURE_DRIVER = r"""
#include "MTLTexture.h"
#include <cassert>
#include <cstdlib>
#include <set>
#include <vector>

namespace utils { u64 _get_main_tid() { return 0; } }
namespace logs { registerer::registerer(channel&) {} }
namespace fmt { [[noreturn]] void raw_verify_error(std::source_location, const char8_t*, usz) { std::abort(); } }

using namespace mtl::texture;
constexpr u32 base = rsx::constants::local_mem_base;
constexpr image_key linear{base, 12, 2, 2, CELL_GCM_TEXTURE_A8R8G8B8, false};

void test_main()
{
	constexpr u32 page = mtl::memory::page_size, offset = page - 8;
	struct mapping
	{
		std::array<u32, 4> ea{2 * page, 3 * page, ~0u, ~0u};
		std::array<u32, 4> io{~0u, ~0u, 0, page};
		u32 get_addr(u32 address) const { return ea.at(address / page) | (address % page); }
	} table;
	struct tile { bool bound; u32 location, offset, size; };
	std::array<tile, 1> tiles{{{false, CELL_GCM_LOCATION_MAIN, page + 11, 32}}};
	const auto map = [&](u32 start, u64 size) { return mtl::memory::map_main(start, size, 4 * page, table, tiles); };
	assert(map(offset, 20) == 3 * page - 8 && map(0, 1) == 2 * page);
	assert(!map(offset, 0) && !map(offset, ~0ull) && !map(~0u, 1) && !map(4 * page - 8, 9));
	assert(!map(2 * page, 1));
	tiles[0].bound = true;
	assert(map(offset, 19) && !map(offset, 20));
	tiles[0].location = CELL_GCM_LOCATION_LOCAL;
	assert(map(offset, 20));
	table.ea[1] = ~0u;
	assert(map(offset, 8) && !map(offset, 9));
	table.ea[1] = page;
	assert(!map(offset, 9));
	table.ea[1] = 3 * page;
	table.io[3] = 0;
	assert(!map(offset, 20));
	table.io[3] = page;
	table.ea[0] = base;
	assert(!map(0, 4));
	table.ea[0] = 2 * page;
	rsx::rsx_state regs;
	auto& raw = regs.registers;
	raw.fill(0);
	raw[NV4097_SET_TEXTURE_IMAGE_RECT] = 0x20002;
	raw[NV4097_SET_TEXTURE_CONTROL0] = 0x80060000;
	raw[NV4097_SET_TEXTURE_CONTROL1] = 0xaae4;
	raw[NV4097_SET_TEXTURE_CONTROL3] = (2 << 20) | 12;
	raw[NV4097_SET_TEXTURE_ADDRESS] = 0x30303;
	raw[NV4097_SET_TEXTURE_FILTER] = 0x1010000;
	for (u32 mode = 0; mode < 256; ++mode)
	{
		raw[NV4097_SET_TEXTURE_FORMAT] = 0x0002a500 | mode;
		const u32 start = mode == 0x2e ? page - 128 : offset;
		raw[NV4097_SET_TEXTURE_OFFSET] = start;
		const auto item = describe(regs, 0, 0, 0, map);
		assert(bool(item) == (mode == 0x2a || mode == 0x2e || mode == 0x3a));
		if (!item) continue;
		const auto key = item->image;
		assert(key.io == start && key.address == 2 * page + start && key.end() > 3 * page);
		std::vector<u8> bytes(key.source_bytes(), 123), decoded(key.decoded_bytes());
		assert(decode_bgra(key, bytes, decoded) && std::all_of(decoded.begin(), decoded.end(), [](u8 byte) { return byte == 123; }));
		cache<int> images;
		images.insert(key, {1, {}}, 1);
		images.insert(linear, {2, {}}, 1);
		images.invalidate(3 * page, 4 * page);
		assert(!images.find(key) && images.find(linear));
		table.ea[1] = ~0u;
		assert(!describe(regs, 0, 0, 0, map));
		table.ea[1] = 3 * page;
	}
}

void test_registers()
{
	rsx::rsx_state regs;
	auto& raw = regs.registers;
	raw.fill(0);
	constexpr u32 unit = 15, offset = unit * 8;
	raw[NV4097_SET_TEXTURE_FORMAT + offset] = 0x0001a529;
	raw[NV4097_SET_TEXTURE_IMAGE_RECT + offset] = 0x20002;
	raw[NV4097_SET_TEXTURE_CONTROL0 + offset] = 0x80060000;
	raw[NV4097_SET_TEXTURE_CONTROL1 + offset] = RSX_TEXTURE_REMAP_IDENTITY;
	raw[NV4097_SET_TEXTURE_CONTROL3 + unit] = 12;
	raw[NV4097_SET_TEXTURE_ADDRESS + offset] = 0x30201;
	raw[NV4097_SET_TEXTURE_FILTER + offset] = 0x2052000;
	const auto sample = describe(regs, unit, 20);
	assert(sample && sample->image == linear && !sample->sampler.min_linear && sample->sampler.mag_linear);
	assert((sample->remap == channel_map{0, 1, 2, 3} && sample->sampler.anisotropy == 1));
	assert(sample->sampler.wrap_s == rsx::texture_wrap_mode::wrap && sample->sampler.wrap_t == rsx::texture_wrap_mode::mirror);
	assert(!describe(regs, 0, 20) && !describe(regs, 16, 20));
	assert(!describe(regs, unit, 19) && !describe(regs, unit, ~0u));
	for (const auto& [reg, bits] : std::array<std::pair<u32, u32>, 20>{{
		{NV4097_SET_TEXTURE_FORMAT, 3}, {NV4097_SET_TEXTURE_FORMAT, 0x14}, {NV4097_SET_TEXTURE_FORMAT, 8},
		{NV4097_SET_TEXTURE_FORMAT, 16}, {NV4097_SET_TEXTURE_FORMAT, 0x4000}, {NV4097_SET_TEXTURE_FORMAT, 0x10000},
		{NV4097_SET_TEXTURE_CONTROL0, 1u << 31}, {NV4097_SET_TEXTURE_CONTROL0, 4},
		{NV4097_SET_TEXTURE_ADDRESS, 16}, {NV4097_SET_TEXTURE_CONTROL0, 0xd00u << 19},
		{NV4097_SET_TEXTURE_CONTROL1, 0x100}, {NV4097_SET_TEXTURE_CONTROL1, 0x10000},
		{NV4097_SET_TEXTURE_FILTER, 1}, {NV4097_SET_TEXTURE_FILTER, 1u << 28}, {NV4097_SET_TEXTURE_ADDRESS, 1u << 12},
		{NV4097_SET_TEXTURE_ADDRESS, 1u << 20}, {NV4097_SET_TEXTURE_ADDRESS, 1u << 24}, {NV4097_SET_TEXTURE_IMAGE_RECT, 2},
		{NV4097_SET_TEXTURE_OFFSET, 1}, {NV4097_SET_TEXTURE_OFFSET, 0x7ffffffc}}})
	{
		raw[reg + offset] ^= bits;
		assert(!describe(regs, unit, 1024));
		raw[reg + offset] ^= bits;
	}
	raw[NV4097_SET_TEXTURE_CONTROL0 + offset] |= 0x70;
	raw[NV4097_SET_TEXTURE_CONTROL1 + offset] = 0xaa6c;
	const auto swapped = describe(regs, unit, 20);
	assert((swapped && swapped->image == linear && swapped->remap == channel_map{2, 1, 0, 3}));
	assert(swapped->sampler.anisotropy == 16 && describe(regs, unit, 20, 6)->sampler.anisotropy == 6);
	cache<int> images;
	std::array<u8, 20> bytes{};
	int uploads = 0;
	const auto upload = [&](const image_key&, std::span<const u8>) { return std::pair{++uploads, 16}; };
	assert(get_or_upload(images, sample->image, bytes, upload) == 1);
	assert(get_or_upload(images, swapped->image, bytes, upload) == 1 && uploads == 1);
	auto opaque = swapped->image;
	opaque.format = CELL_GCM_TEXTURE_D8R8G8B8;
	assert(get_or_upload(images, opaque, bytes, upload) == 2 && !images.find(linear));
	raw[NV4097_SET_TEXTURE_CONTROL0 + offset] &= ~0x70u;
	raw[NV4097_SET_TEXTURE_CONTROL1 + offset] = RSX_TEXTURE_REMAP_IDENTITY;
	raw[NV4097_SET_TEXTURE_FORMAT + offset] = 0x0002a529;
	raw[NV4097_SET_TEXTURE_CONTROL0 + offset] |= 0x80u << 19;
	const auto chain = describe(regs, unit, 28);
	assert(chain && chain->image.levels == 2 && chain->sampler.mip == mip_filter::linear);
	assert(chain->sampler.min_lod == 128 && chain->sampler.max_lod == 256 && !describe(regs, unit, 27));
	raw[NV4097_SET_TEXTURE_FORMAT + offset] = 0xffffa529;
	assert(describe(regs, unit, 28)->image == chain->image);
	raw[NV4097_SET_TEXTURE_FORMAT + offset] = 0x0001a529;
	for (u32 pitch : {0, 4, 9, 16388})
	{
		raw[NV4097_SET_TEXTURE_CONTROL3 + unit] = pitch;
		assert(!describe(regs, unit, 65536));
	}
	for (u32 format = 0x80; format < 0xa0; ++format)
	for (u32 layout : {0, 0x20})
	{
		raw[NV4097_SET_TEXTURE_FORMAT + offset] = 0x10029 | ((format | layout) << 8);
		raw[NV4097_SET_TEXTURE_CONTROL3 + unit] = 32;
		const auto result = describe(regs, unit, 64);
		const bool supported = (format >= 0x81 && format <= 0x88) || format == 0x8b || (format >= 0x8d && format <= 0x8f) ||
			format == 0x97 || format == 0x9d || format == 0x9e;
		assert(bool(result) == supported);
		if (!result) continue;
		const u32 tight = format == 0x81 ? 2 : format == 0x85 || format == 0x86 || format == 0x9e ? 8 :
			format == 0x87 || format == 0x88 ? 16 : 4;
		assert(result->image.format == format && result->image.swizzled == !layout && result->image.pitch == (layout ? 32 : tight));
		raw[NV4097_SET_TEXTURE_FORMAT + offset] |= 4;
		const auto cube = describe(regs, unit, 1024);
		assert(cube && cube->image.dimension == texture_dimension_cubemap);
		raw[NV4097_SET_TEXTURE_FORMAT + offset] ^= 0x14;
		raw[NV4097_SET_TEXTURE_CONTROL3 + unit] |= 2 << 20;
		const auto volume = describe(regs, unit, 1024);
		assert(bool(volume) == ((format < 0x86 || format > 0x88) && format != 0x8d && format != 0x8e));
	}
}

void test_dimensions()
{
	rsx::rsx_state regs;
	auto& raw = regs.registers;
	raw.fill(0);
	constexpr u32 unit = 11, offset = unit * 8;
	auto& format = raw[NV4097_SET_TEXTURE_FORMAT + offset];
	auto& address = raw[NV4097_SET_TEXTURE_ADDRESS + offset];
	auto& control3 = raw[NV4097_SET_TEXTURE_CONTROL3 + unit];
	raw[NV4097_SET_TEXTURE_OFFSET + offset] = 128;
	raw[NV4097_SET_TEXTURE_IMAGE_RECT + offset] = 0x20002;
	raw[NV4097_SET_TEXTURE_CONTROL0 + offset] = 0x80060040;
	raw[NV4097_SET_TEXTURE_CONTROL1 + offset] = 0xaa6c;
	raw[NV4097_SET_TEXTURE_FILTER + offset] = 0x02060000;
	control3 = (3 << 20) | 12;
	address = 0x010203;
	for (u32 mode = 0; mode < 256; ++mode)
	{
		format = 0xffffa500 | mode;
		const auto result = describe(regs, unit, 1024);
		assert(bool(result) == (mode == 0x29 || mode == 0x2d || mode == 0x39));
		if (!result) continue;
		const auto& image = result->image;
		assert(image.dimension == (mode == 0x29 ? texture_dimension_2d : mode == 0x2d ? texture_dimension_cubemap : texture_dimension_3d));
		assert(image.depth == (mode == 0x39 ? 3 : 1) && image.faces() == (mode == 0x2d ? 6 : 1));
		assert(image.pitch == 12 && image.levels == 2 && image.address == base + 128);
		const u32 bytes = mode == 0x29 ? 28 : mode == 0x2d ? 208 : 76;
		assert(image.source_bytes() == bytes && describe(regs, unit, 128 + bytes) && !describe(regs, unit, 127 + bytes));
		assert((result->remap == channel_map{2, 1, 0, 3} && result->sampler.anisotropy == 8));
		assert(result->sampler.mip == mip_filter::linear && result->sampler.max_lod == 256);
		std::set<sampler_key> keys;
		for (u32 wrap = 0; wrap < 16; ++wrap)
		{
			address = (wrap << 16) | 0x203;
			const auto changed = describe(regs, unit, 1024, 6);
			assert(bool(changed) == (mode == 0x29 || (wrap >= 1 && wrap <= 3) || wrap == 5));
			if (!changed) continue;
			assert(changed->image == image && changed->sampler.anisotropy == 6);
			assert(static_cast<u32>(changed->sampler.wrap_r) == (mode == 0x29 || wrap == 5 ? 3 : wrap));
			keys.insert(changed->sampler);
		}
		assert(keys.size() == (mode == 0x29 ? 1 : 3));
		address = 0x010203;
	}
	format = 0x0002852d;
	control3 = 0xffffffff;
	const auto cube = describe(regs, unit, 128 + 660);
	assert(cube && cube->image.pitch == 8 && cube->image.depth == 1 && !describe(regs, unit, 128 + 659));
	raw[NV4097_SET_TEXTURE_IMAGE_RECT + offset] = 0x20001;
	assert(!describe(regs, unit, 1024));
	format = 0xffff8539;
	control3 = 8 << 20;
	const auto deep = describe(regs, unit, 1024);
	assert(deep && deep->image.depth == 8 && deep->image.levels == 2 && deep->image.layout().levels[1].depth == 4);
	for (u32 depth : {0, 3, 2049, 4095})
	{
		control3 = depth << 20;
		assert(!describe(regs, unit, mtl::scanout::max_local_bytes));
	}
}

void test_remaps()
{
	constexpr std::array<u8, 6> lanes{11, 22, 33, 44, 0, 255};
	constexpr channel_map argb{44, 11, 22, 33};
	u32 accepted = 0;
	for (u32 control = 0; control < 65536; ++control)
	{
		const auto result = decode_remap(control);
		bool valid = true;
		for (u32 index = 0; index < 4; ++index)
		{
			const u32 mode = (control >> (8 + index * 2)) & 3;
			valid &= mode != 3;
			if (!result) continue;
			const u32 input = (control >> (index * 2)) & 3;
			const u8 lane = (*result)[(index + 3) % 4];
			assert(lane < lanes.size() && lanes[lane] == (mode == 2 ? argb[input] : mode * 255));
		}
		assert(bool(result) == valid);
		accepted += valid;
	}
	assert(accepted == 20736 && !decode_remap(0x1aae4) && !decode_remap(0x80000000));
	assert((decode_remap(0xaafe) == channel_map{2, 2, 2, 1}));
}

void test_samplers()
{
	std::set<sampler_key> keys;
	for (u32 wrap_s = 0; wrap_s < 16; ++wrap_s)
	for (u32 wrap_t = 0; wrap_t < 16; ++wrap_t)
	for (u32 min_filter = 0; min_filter < 8; ++min_filter)
	for (u32 mag_filter = 0; mag_filter < 8; ++mag_filter)
	{
		const auto key = decode_sampler(wrap_s | (wrap_t << 8), (min_filter << 16) | (mag_filter << 24));
		const auto valid = [](u32 mode) { return (mode >= 1 && mode <= 3) || mode == 5; };
		assert(key.has_value() == (valid(wrap_s) && valid(wrap_t) && min_filter >= 1 && min_filter <= 6 && mag_filter >= 1 && mag_filter <= 2));
		if (!key) continue;
		assert(key->min_linear == !(min_filter & 1) && key->mag_linear == (mag_filter == 2));
		keys.insert(*key);
	}
	assert(keys.size() == 36 && decode_sampler(0x505, 0x1020000) == decode_sampler(0x303, 0x1060000));
	constexpr u32 clamps = (0x180u << 19) | (0x280u << 7);
	for (u32 filter = 1; filter <= 6; ++filter)
	{
		const auto key = decode_sampler(0x303, 0x1000000 | (filter << 16), clamps, 4);
		assert(key && key->mip == (filter <= 2 ? mip_filter::none : filter <= 4 ? mip_filter::nearest : mip_filter::linear));
		assert(key->min_lod == (filter <= 2 ? 0 : 384) && key->max_lod == (filter <= 2 ? 0 : 640));
		assert(key->min_linear == !(filter & 1) && !key->mag_linear);
	}
	const auto last = decode_sampler(0x303, 0x1060000, clamps, 2);
	assert(last->min_lod == 256 && last->max_lod == 256);
	assert(last != decode_sampler(0x303, 0x1060000, clamps, 3));
	assert(!decode_sampler(0x303, 0x1060000, 1u << 19, 2) && !decode_sampler(0x303, 0x1060000, clamps, 0));
	keys.clear();
	constexpr u8 ratios[] = {1, 2, 4, 6, 8, 10, 12, 16};
	for (u32 index = 0; index < 8; ++index)
	{
		const auto key = decode_sampler(0x303, 0x2060000, clamps | (index << 4), 4);
		assert(key && key->anisotropy == ratios[index] && key->min_lod == 384 && key->max_lod == 640);
		assert(key == decode_sampler(0x303, 0x2060000, clamps, 4, ratios[index]));
		assert(key == decode_sampler(0x303, 0x2060000, clamps | (index << 4), 4, 14));
		keys.insert(*key);
	}
	assert(keys.size() == 8);
}

void test_mips()
{
	constexpr image_key padded{base, 24, 5, 3, linear.format, false, 3};
	constexpr auto chain = padded.layout();
	static_assert(chain.levels[1].width == 2 && chain.levels[1].height == 1 && chain.levels[1].pitch == 24);
	static_assert(chain.levels[1].source_offset == 72 && chain.levels[2].source_offset == 96);
	static_assert(chain.levels[1].decoded_offset == 60 && chain.levels[2].decoded_offset == 68);
	static_assert(padded.source_bytes() == 100 && padded.decoded_bytes() == 72 && padded.end() == base + 100);
	static_assert(padded.valid(100) && !padded.valid(99));
	static_assert(!image_key{base, 24, 5, 3, linear.format, false, 4}.valid(256));
	static_assert(!image_key{base, 24, 5, 3, linear.format, false, 0}.valid(256));
	static_assert(!image_key{base, 16384, 4096, 2048, linear.format, false, 2}.valid(mtl::scanout::max_local_bytes));
	static_assert(!image_key{base, 16384, 1, 2048, linear.format, false, 2}.valid(mtl::scanout::max_local_bytes));
	std::array<u8, 100> source{};
	std::array<u8, 72> output{};
	source[72] = 11;
	source[79] = 22;
	source[97] = 33;
	assert(decode_bgra(padded, source, output) && output[63] == 11 && output[64] == 22 && output[70] == 33);
	assert(!decode_bgra(padded, std::span(source).first(99), output));
	assert(!decode_bgra(padded, source, std::span(output).first(71)));
	constexpr image_key packed{base, 32, 8, 4, linear.format, true, 4};
	static_assert(packed.layout().levels[1].pitch == 16 && packed.layout().levels[3].source_offset == 168);
	std::array<u8, 172> morton{}, decoded{};
	morton[128 + 2 * 4] = 34;
	morton[171] = 56;
	assert(decode_bgra(packed, morton, decoded) && decoded[147] == 34 && decoded[168] == 56);
	for (u8 format : {CELL_GCM_TEXTURE_COMPRESSED_DXT1, CELL_GCM_TEXTURE_COMPRESSED_DXT23, CELL_GCM_TEXTURE_COMPRESSED_DXT45})
	for (bool tight : {false, true})
	{
		const u32 block = format == CELL_GCM_TEXTURE_COMPRESSED_DXT1 ? 8 : 16;
		const image_key image{base, block * (tight ? 4u : 5u), 16, 8, format, tight, 2};
		const auto layout = image.layout();
		assert(image.level_limit() == 2 && layout.levels[1].source_offset == 2 * image.pitch);
		assert(layout.levels[1].pitch == (tight ? 2 * block : image.pitch) && image.source_bytes() == 2 * (image.pitch + block));
		std::array<u8, 192> blocks{};
		std::array<u8, 640> colors{};
		blocks[2 * image.pitch + block - 8] = 31;
		assert(decode_bgra(image, blocks, colors) && colors[512] == 255 && colors[528] == 0 && colors[0] == 0);
	}
	assert((!image_key{base, 24, 12, 8, CELL_GCM_TEXTURE_COMPRESSED_DXT1, true, 2}.valid(64)));
	cache<int> images;
	int uploads = 0;
	const auto load = [&]() { return get_or_upload(images, padded, source, [&](auto, auto) { return std::pair{++uploads, 72}; }); };
	assert(load() == 1 && load() == 1);
	auto single = padded;
	single.levels = 1;
	assert(!images.find(single));
	++source.back();
	assert(load() == 2);
	images.invalidate(base + 99, base + 100);
	assert(load() == 3);
}

void test_cube_faces()
{
	constexpr auto cube = texture_dimension_cubemap;
	constexpr image_key pitched{base, 12, 2, 2, linear.format, false, 2, cube};
	constexpr image_key packed{base, 8, 2, 2, linear.format, true, 2, cube};
	static_assert(pitched.valid(208) && !pitched.valid(207) && pitched.decoded_bytes() == 120);
	static_assert(packed.valid(660) && !packed.valid(659) && packed.decoded_bytes() == 120);
	static_assert(!image_key{base + 4, 12, 2, 2, linear.format, false, 1, cube}.valid(1024));
	static_assert(!image_key{base, 12, 2, 2, linear.format, false, 1, cube, 2}.valid(1024));
	static_assert(!image_key{base, 2048, 2048, 2048, CELL_GCM_TEXTURE_B8, true, 1, cube}.valid(mtl::scanout::max_local_bytes));
	static_assert(!image_key{base, 16384, 512, 512, CELL_GCM_TEXTURE_B8, false, 1, cube}.valid(mtl::scanout::max_local_bytes));
	static_assert(image_key{base, 16, 8, 8, CELL_GCM_TEXTURE_R5G6B5, true, 1, cube}.source_bytes() == 768);
	static_assert(image_key{base, 32, 8, 8, linear.format, true, 4, cube}.source_bytes() == 5 * 384 + 340);
	for (const auto& image : {pitched, packed})
	{
		const u32 stride = image.swizzled ? 128 : 36;
		const u32 mip = image.swizzled ? 16 : 24;
		const auto layout = image.layout();
		assert(layout.source_face_stride == stride && layout.decoded_face_stride == 20);
		std::vector<u8> source(image.source_bytes(), 0xcd), output(120), expected(120);
		for (u32 face = 0; face < 6; ++face)
		{
			assert(layout.subresource(face, 0).source_offset == face * stride);
			assert(layout.subresource(face, 0).upload_row_bytes() == 8 && !layout.subresource(face, 0).upload_image_bytes());
			assert(layout.subresource(face, 1).source_offset == face * stride + mip);
			assert(layout.subresource(face, 1).decoded_offset == face * 20 + 16);
			for (u32 pixel = 0; pixel < 5; ++pixel)
			{
				const u32 offset = face * stride + (pixel == 4 ? mip : pixel / 2 * image.pitch + pixel % 2 * 4);
				const u32 dst = face * 20 + pixel * 4;
				for (u32 lane = 0; lane < 4; ++lane)
					source[offset + lane] = expected[dst + 3 - lane] = dst + lane;
			}
		}
		assert(decode_bgra(image, source, output) && output == expected);
		assert(!decode_bgra(image, std::span(source).first(source.size() - 1), output));
		assert(!decode_bgra(image, source, std::span(output).first(119)));
		cache<int> images;
		int uploads = 0;
		const auto load = [&]() { return get_or_upload(images, image, source, [&](auto, auto) { return std::pair{++uploads, 120}; }); };
		assert(load() == 1 && load() == 1);
		++source.back();
		assert(load() == 2 && images.overlaps(image.end() - 1, 1) && !images.overlaps(image.end(), 1));
		images.invalidate(image.end() - 1, image.end());
		assert(!images.find(image));
	}
	constexpr image_key dxt{base, 16, 8, 8, CELL_GCM_TEXTURE_COMPRESSED_DXT1, true, 2, cube};
	static_assert(dxt.source_bytes() == 680 && dxt.decoded_bytes() == 1920);
	std::array<u8, 680> blocks{};
	std::array<u8, 1920> pixels{};
	blocks[128 + 24] = blocks[640 + 32] = 31;
	assert(decode_bgra(dxt, blocks, pixels));
	assert(pixels[320 + (4 * 8 + 4) * 4] == 255 && pixels[320 + 256] == 0 && pixels[1856] == 255);
}

void test_volumes()
{
	constexpr auto volume = texture_dimension_3d;
	constexpr image_key image{base, 24, 5, 3, linear.format, false, 3, volume, 5};
	constexpr auto chain = image.layout();
	static_assert(image.valid(412) && !image.valid(411) && image.decoded_bytes() == 320);
	static_assert(chain.levels[1].depth == 2 && chain.levels[1].source_offset == 360 && chain.levels[1].decoded_offset == 300);
	static_assert(chain.levels[2].depth == 1 && chain.levels[2].source_offset == 408 && chain.levels[2].decoded_offset == 316);
	static_assert(chain.levels[0].upload_row_bytes() == 20 && chain.levels[0].upload_image_bytes() == 60);
	static_assert(chain.levels[1].upload_row_bytes() == 8 && chain.levels[1].upload_image_bytes() == 8);
	static_assert(chain.levels[2].upload_row_bytes() == 4 && !chain.levels[2].upload_image_bytes());
	static_assert(!image_key{base, 20, 5, 3, linear.format, true, 1, volume, 4}.valid(1024));
	static_assert(!image_key{base, 4, 1, 1, linear.format, false, 1, texture_dimension_2d, 2}.valid(1024));
	static_assert(!image_key{base, 4, 1, 1, linear.format, false, 1, texture_dimension_1d}.valid(1024));
	static_assert(!image_key{base, 2049, 2049, 1, CELL_GCM_TEXTURE_B8, false, 1, volume, 1}.valid(4096));
	static_assert(!image_key{base, 1, 1, 2049, CELL_GCM_TEXTURE_B8, false, 1, volume, 1}.valid(4096));
	static_assert(image_key{base, 1, 1, 1, CELL_GCM_TEXTURE_B8, true, 1, volume, 2048}.valid(2048));
	static_assert(!image_key{base, 256, 256, 256, CELL_GCM_TEXTURE_B8, false, 1, volume, 129}.valid(mtl::scanout::max_local_bytes));
	static_assert(!image_key{base, 16384, 1, 2, CELL_GCM_TEXTURE_B8, false, 1, volume, 1025}.valid(mtl::scanout::max_local_bytes));
	std::array<u8, 412> source{};
	std::array<u8, 320> output{}, expected{};
	source.fill(0xcd);
	u32 dst = 0;
	for (u32 row = 0; row < 18; ++row)
	for (u32 column = 0; column < (row < 15 ? 5u : row < 17 ? 2u : 1u); ++column)
	{
		for (u32 lane = 0; lane < 4; ++lane)
			source[row * 24 + column * 4 + lane] = expected[dst + 3 - lane] = row + column * 32 + lane;
		dst += 4;
	}
	assert(decode_bgra(image, source, output) && output == expected);
	assert(!decode_bgra(image, std::span(source).first(411), output));
	assert(!decode_bgra(image, source, std::span(output).first(319)));
	cache<int> images;
	int uploads = 0;
	const auto load = [&](image_key key)
	{
		return get_or_upload(images, key, std::span(source).first(key.source_bytes()), [&](auto, auto) { return std::pair{++uploads, 0}; });
	};
	auto thin = linear;
	thin.dimension = volume;
	assert(load(linear) == 1 && load(thin) == 2 && !images.find(linear));
	thin.depth = 2;
	assert(load(thin) == 3 && load(image) == 4 && load(image) == 4);
	++source.back();
	assert(load(image) == 5);
	images.invalidate(base + 359, base + 360);
	assert(!images.find(image));
}

void test_argb()
{
	const u8 source[] = {1,2,3,4, 5,6,7,8, 99,99,99,99, 9,10,11,12, 0,14,15,16};
	std::array<u8, 16> output{};
	assert(decode_bgra(linear, source, output));
	assert((output == std::array<u8, 16>{4,3,2,1, 8,7,6,5, 12,11,10,9, 16,15,14,0}));
	assert(!decode_bgra(linear, {source, 19}, output) && !decode_bgra(linear, source, {output.data(), 15}));
	assert(!decode_bgra({}, source, output));
	assert((!image_key{base, 12, 3, 2, linear.format, true}.valid(24)));
	assert((!image_key{base, 16384, 4096, 4096, linear.format, false}.valid(mtl::scanout::max_local_bytes)));
	assert((!image_key{base, 0xfffffffc, 1, 65535, linear.format, false}.valid(1024)));
	for (u16 width : {1, 2, 4, 8, 16})
	for (u16 height : {1, 2, 4, 8, 16})
	{
		const image_key packed{base, width * 4u, width, height, linear.format, true};
		std::array<u8, 1024> input{}, expected{}, decoded{};
		for (u32 row = 0; row < height; ++row)
		for (u32 column = 0; column < width; ++column)
		{
			u32 index = 0, shift = 0;
			for (u32 bit = 1; bit < std::max(width, height); bit *= 2)
			{
				if (bit < width) index |= !!(column & bit) << shift++;
				if (bit < height) index |= !!(row & bit) << shift++;
			}
			input[index * 4 + 1] = expected[(row * width + column) * 4 + 2] = row * width + column;
		}
		assert(decode_bgra(packed, input, decoded) && decoded == expected);
	}
}

void test_color_formats()
{
	using pixel = std::array<u8, 4>;
	const auto check = [](u8 format, std::initializer_list<u8> texel, pixel expected)
	{
		const u32 bytes = static_cast<u32>(texel.size());
		image_key image{base + bytes, 4 * bytes, 3, 2, format, false, 2};
		const auto chain = image.layout();
		assert(chain.levels[1].source_offset == 8 * bytes && chain.levels[1].decoded_offset == 24);
		assert(chain.source_bytes == 9 * bytes && chain.decoded_bytes == 28 && image.valid(10 * bytes));
		assert(!image.valid(10 * bytes - 1) && image.end() == base + 10 * bytes);
		std::array<u8, 37> padded{};
		auto input = std::span(padded).subspan(1, chain.source_bytes);
		for (u32 index : {0, 1, 2, 4, 5, 6, 8}) std::copy(texel.begin(), texel.end(), input.data() + index * bytes);
		std::array<u8, 29> output{};
		output.back() = 77;
		assert(!decode_bgra(image, input.first(input.size() - 1), output));
		assert(!decode_bgra(image, input, std::span(output).first(27)));
		assert(decode_bgra(image, input, output) && output.back() == 77);
		for (u32 index = 0; index < 7; ++index)
			assert(std::equal(expected.begin(), expected.end(), output.data() + index * 4));
		if (bytes > 1)
		{
			++image.address;
			assert(!image.valid(128));
			--image.address;
			--image.pitch;
			assert(!image.valid(128));
		}
		image.pitch = 2 * bytes;
		assert(!image.valid(128));
	};
	check(CELL_GCM_TEXTURE_B8, {123}, {123, 123, 123, 255});
	check(CELL_GCM_TEXTURE_G8B8, {0x12, 0x34}, {0x34, 0x12, 0x34, 0x12});
	check(CELL_GCM_TEXTURE_D8R8G8B8, {0, 17, 34, 51}, {51, 34, 17, 255});
	check(CELL_GCM_TEXTURE_R5G6B5, {0xf8, 0}, {0, 0, 255, 255});
	check(CELL_GCM_TEXTURE_R5G6B5, {0x07, 0xe0}, {0, 255, 0, 255});
	check(CELL_GCM_TEXTURE_R5G6B5, {0x84, 0x10}, {132, 130, 132, 255});
	check(CELL_GCM_TEXTURE_R6G5B5, {0x82, 0x10}, {132, 132, 130, 255});
	check(CELL_GCM_TEXTURE_A1R5G5B5, {0x7c, 0x1f}, {255, 0, 255, 0});
	check(CELL_GCM_TEXTURE_A1R5G5B5, {0x83, 0xe0}, {0, 255, 0, 255});
	check(CELL_GCM_TEXTURE_D1R5G5B5, {0x7c, 0x1f}, {255, 0, 255, 255});
	check(CELL_GCM_TEXTURE_R5G5B5A1, {0x07, 0xfe}, {255, 255, 0, 0});
	check(CELL_GCM_TEXTURE_R5G5B5A1, {0xf8, 1}, {0, 0, 255, 255});
	check(CELL_GCM_TEXTURE_A4R4G4B4, {0x12, 0x34}, {0x44, 0x33, 0x22, 0x11});
	static_assert(!image_key{base, 4096, 4096, 2049, CELL_GCM_TEXTURE_B8, false}.valid(mtl::scanout::max_local_bytes));
	static_assert(image_key{base, 4096, 4096, 2048, CELL_GCM_TEXTURE_B8, false}.valid(mtl::scanout::max_local_bytes));
}

void test_morton_mips()
{
	for (u8 format : {CELL_GCM_TEXTURE_B8, CELL_GCM_TEXTURE_R5G6B5, CELL_GCM_TEXTURE_A8R8G8B8})
	for (u16 width : {1, 2, 3, 4, 6, 8, 12, 16, 24})
	for (u16 height : {1, 2, 3, 4, 6, 8, 12, 16, 24})
	for (u16 depth : {1, 2, 4, 8, 16})
	{
		const u32 bytes = format == CELL_GCM_TEXTURE_B8 ? 1 : format == CELL_GCM_TEXTURE_R5G6B5 ? 2 : 4;
		const auto levels = static_cast<u16>(std::bit_width(std::max(width, height)));
		const image_key image{base, width * bytes, width, height, format, true, levels,
			depth == 1 ? texture_dimension_2d : texture_dimension_3d, depth};
		const u32 side = std::min(width, height);
		if (!std::has_single_bit(side) || std::max(width, height) % side || (depth > 1 && !std::has_single_bit(std::max(width, height))))
		{
			assert(!image.valid(mtl::scanout::max_local_bytes));
			continue;
		}
		std::vector<u8> input(image.source_bytes()), expected(image.decoded_bytes()), decoded(image.decoded_bytes());
		u32 count = 0;
		for (u32 level = 0; level < image.levels; ++level)
		{
			const u32 wide = std::max(1, width >> level), high = std::max(1, height >> level), deep = std::max(1, depth >> level);
			const auto layout = image.layout().levels[level];
			assert(layout.source_offset == count * bytes && layout.pitch == wide * bytes && layout.decoded_offset == count * 4);
			assert(layout.width == wide && layout.height == high && layout.depth == deep);
			for (u32 slice = 0; slice < deep; ++slice)
			for (u32 row = 0; row < high; ++row)
			for (u32 column = 0; column < wide; ++column)
			{
				u32 index = 0, shift = 0;
				for (u32 bit = 1; bit < std::max({wide, high, deep}); bit *= 2)
				{
					if (bit < wide) index |= !!(column & bit) << shift++;
					if (bit < high) index |= !!(row & bit) << shift++;
					if (bit < deep) index |= !!(slice & bit) << shift++;
				}
				assert(index < wide * high * deep);
				const u32 output = count + (slice * high + row) * wide + column;
				const u8 value = (output + 1) % 31;
				input[(count + index + 1) * bytes - 1] = value;
				expected[output * 4] = bytes == 2 ? (value * 255 + 15) / 31 : value;
				if (bytes == 1) expected[output * 4 + 1] = expected[output * 4 + 2] = value;
				if (bytes != 4) expected[output * 4 + 3] = 255;
			}
			count += wide * high * deep;
		}
		assert(image.valid(count * bytes) && !image.valid(count * bytes - 1) && image.decoded_bytes() == count * 4);
		assert(decode_bgra(image, input, decoded) && decoded == expected);
	}
}

void test_shared_pairs()
{
	for (u8 format : {CELL_GCM_TEXTURE_COMPRESSED_B8R8_G8R8, CELL_GCM_TEXTURE_COMPRESSED_R8B8_R8G8})
	for (bool packed : {false, true})
	{
		const image_key image{base, packed ? 8u : 12u, 3, 2, format, packed, 2};
		const u32 tail = image.pitch * 2;
		assert(image.valid(tail + 4) && !image.valid(tail + 3) && image.source_bytes() == tail + 4);
		assert(image.columns() == 2 && image.rows() == 2 && image.layout().levels[1].pitch == (packed ? 4 : 12));
		std::array<u8, 28> input{};
		for (u32 offset : {0u, 4u, image.pitch, image.pitch + 4, tail})
		{
			const std::array<u8, 4> pair = format == CELL_GCM_TEXTURE_COMPRESSED_B8R8_G8R8 ?
				std::array<u8, 4>{11, 33, 22, 44} : std::array<u8, 4>{33, 11, 44, 22};
			std::copy(pair.begin(), pair.end(), input.data() + offset);
		}
		std::array<u8, 29> output{};
		assert(!decode_bgra(image, std::span(input).first(tail + 3), output));
		assert(decode_bgra(image, std::span(input).first(tail + 4), output));
		const std::array<u8, 29> expected{11,22,33,255, 11,22,44,255, 11,22,33,255,
			11,22,33,255, 11,22,44,255, 11,22,33,255, 11,22,33,255, 0};
		assert(output == expected);
	}
}

void test_dxt()
{
	image_key image{base, 24, 5, 5, CELL_GCM_TEXTURE_COMPRESSED_DXT1, false};
	std::array<u8, 41> bytes{};
	auto source = std::span(bytes).subspan(1);
	std::array<u8, 101> output{};
	output.back() = 99;
	source[1] = 0xf8;
	source[2] = 31;
	source[4] = 0xe4;
	source[12] = 3;
	source[24] = 0xe0;
	source[25] = 7;
	source[32] = 31;
	assert(image.source_bytes() == 40 && image.valid(40) && !image.valid(39));
	assert(!decode_bgra(image, source.first(39), output) && decode_bgra(image, source, output));
	const u8 top[] = {0,0,255,255, 255,0,0,255, 85,0,170,255, 170,0,85,255, 0,0,0,0};
	assert(!std::memcmp(output.data(), top, sizeof(top)) && output[81] == 255 && output[96] == 255 && output.back() == 99);
	image = {base, 16, 4, 1, CELL_GCM_TEXTURE_COMPRESSED_DXT23, true};
	bytes.fill(0);
	source[0] = 0xf1;
	source[1] = 0x80;
	source[9] = 0xf8;
	assert(decode_bgra(image, source, output) && output[2] == 255 && output[3] == 17 && output[7] == 255 && output[11] == 0 && output[15] == 136);
	image.format = CELL_GCM_TEXTURE_COMPRESSED_DXT45;
	source[0] = 255;
	source[1] = 0;
	source[2] = 0x88;
	source[3] = 6;
	assert(decode_bgra(image, source, output) && output[3] == 255 && output[7] == 0 && output[11] == 218 && output[15] == 182);
	source[0] = 10;
	source[1] = 20;
	source[2] = 0x3e;
	assert(decode_bgra(image, source, output) && output[3] == 0 && output[7] == 255);
	image = {base, 32, 16, 8, CELL_GCM_TEXTURE_COMPRESSED_DXT1, true};
	std::array<u8, 64> blocks{};
	std::array<u8, 512> packed{};
	blocks[16] = 31;
	assert(decode_bgra(image, blocks, packed) && packed[32] == 255 && packed[256] == 0);
}

void test_cache()
{
	cache<int> images;
	std::array<u8, 20> source{};
	int uploads = 0;
	usz allocated = 16;
	const auto upload = [&](const image_key&, std::span<const u8>) { return std::pair{++uploads, allocated}; };
	const auto load = [&](image_key key) { return get_or_upload(images, key, source, upload); };
	assert(load(linear) == 1 && load(linear) == 1 && uploads == 1);
	for (const auto& other : {image_key{base, 8, 2, 2, linear.format, false}, image_key{base, 12, 1, 2, linear.format, false},
		image_key{base, 12, 2, 1, linear.format, false}, image_key{base, 12, 2, 2, linear.format, true},
		image_key{base, 12, 2, 2, CELL_GCM_TEXTURE_COMPRESSED_DXT1, false}})
		assert(!images.find(other));
	source[6] = 1;
	assert(load(linear) == 2 && load(linear) == 2);
	images.invalidate(base + 20, base + 21);
	assert(load(linear) == 2);
	images.invalidate(base + 19, base + 20);
	assert(load(linear) == 3);
	source[12] = 1;
	assert(!get_or_upload(images, linear, source, [](auto, auto) { return std::pair{0, 16}; }) && !images.find(linear));
	assert(!get_or_upload(images, linear, std::span(source).first(19), upload) && uploads == 3);
	const auto at = [](u32 slot) { auto key = linear; key.address += 32 * slot; return key; };
	for (u32 slot = 0; slot < images.entry_limit; ++slot) assert(load(at(slot)));
	assert(images.find(at(0)) && load(at(images.entry_limit)) && images.find(at(0)) && !images.find(at(1)));
	allocated = images.byte_limit - source.size();
	assert(load(at(100)) && !images.find(linear));
	++allocated;
	assert(!load(linear) && images.find(at(100)));
	rsx::blit_dst_info dst{};
	dst.rsx_address = at(100).address;
	dst.clip_width = dst.clip_height = 1;
	dst.bpp = 4;
	images.invalidate_blit(dst);
	assert(!images.find(at(100)));
}

int main()
{
	test_main();
	test_registers();
	test_dimensions();
	test_remaps();
	test_samplers();
	test_mips();
	test_cube_faces();
	test_volumes();
	test_argb();
	test_color_formats();
	test_morton_mips();
	test_shared_pairs();
	test_dxt();
	test_cache();
}
"""


SHADER_DRIVER = r"""
#include "MTLShader.h"
#include "MTLSurface.h"
#include "Emu/RSX/Program/RSXFragmentProgram.h"
#include "Emu/RSX/Program/RSXVertexProgram.h"
#include <cassert>

namespace utils { u64 _get_main_tid() { return 0; } }

using namespace mtl::shader;
using enum rsx::texture_dimension_extended;
using words = std::vector<u32>;
constexpr state vp{stage::vertex, CELL_GCM_ATTRIB_OUTPUT_MASK_TEX0};
constexpr state fp = []
{
	state config{stage::fragment, 0, CELL_GCM_SHADER_CONTROL_32_BITS_EXPORTS};
	config.textures[5] = texture_dimension_2d;
	return config;
}();
constexpr u32 vin = 0x1b02, vc = 0x1b03, fin = 0x1c801, fc = 0x1c802;

words vertex(u32 op, u32 dst = 0, u32 attr = 0, u32 first = vin, u32 second = vin, u32 third = vin)
{
	return {0x401f9c00, (op << 22) | (attr << 8) | (first >> 9),
		(first << 23) | (second << 6) | (third >> 11), (third << 21) | 0x1ff81 | (dst << 2)};
}

u32 guest(u32 word)
{
	return ((word >> 8) & 0x00ff00ff) | ((word << 8) & 0xff00ff00);
}

words fragment(u32 op, u32 attr = 4, u32 first = fin, u32 second = fin, u32 third = fin)
{
	return {guest(((op & 63) << 24) | (5 << 17) | (attr << 13) | 0x1e01),
		guest(first | (7 << 18)), guest(second | ((op >> 6) << 31)), guest(third)};
}

void append(words& dst, const words& src)
{
	dst.insert(dst.end(), src.begin(), src.end());
}

void rejected(state config, const words& code)
{
	const auto result = program(config, code).translate();
	assert(!result.error.empty() && result.source.empty() && !result.layout.vertex_inputs && !result.layout.varyings);
	assert(!result.layout.fragment_outputs && !result.layout.texture_samplers && result.layout.constant_offsets.empty());
}

void test_color_triangle()
{
	auto positions = vertex(RSX_VEC_OPCODE_MOV);
	positions[3] &= ~1u;
	append(positions, vertex(RSX_VEC_OPCODE_MOV, 1, 3));
	const auto colors = fragment(RSX_FP_OPCODE_MOV, 1);
	function_cache<int> cache;
	const auto compile = [](stage type, const std::string& source, std::string&)
	{
		assert(source.find(type == stage::vertex ? "result.v1 = attrs.a3;" : "r0 = saturate(values.v1);") != std::string::npos);
		assert(source.find("remap") == std::string::npos);
		return 1;
	};
	const auto& vs = cache.get({{stage::vertex, CELL_GCM_ATTRIB_OUTPUT_MASK_FRONTDIFFUSE}, positions}, compile);
	const auto& fs = cache.get({{stage::fragment, 0, CELL_GCM_SHADER_CONTROL_32_BITS_EXPORTS}, colors}, compile);
	mtl::framebuffer bound{};
	bound[0] = {rsx::constants::local_mem_base, 256, 64, 64, rsx::surface_color_format::a8r8g8b8};
	auto pair = mtl::prepare_targets(bound);
	assert(pair && bind_shaders(*pair, vs, fs) && pair->vertex_inputs == 9 && vs.layout.varyings == 2 && fs.layout.varyings == 2);
	bound[0].aa = rsx::surface_antialiasing::diagonal_centered_2_samples;
	assert(mtl::prepare_targets(bound)->samples == 2);
	bound.back().address = rsx::constants::local_mem_base + 0x10000;
	bound.back().depth = rsx::surface_depth_format2::z16_uint;
	assert(!mtl::prepare_targets(bound));
	bound.back().aa = bound[0].aa;
	assert(mtl::prepare_targets(bound)->samples == 2);
	pair->depth_stencil.alpha.enabled = true;
	assert(!bind_shaders(*pair, vs, fs));
	auto tested = fp;
	tested.alpha = pair->depth_stencil.alpha;
	assert(bind_shaders(*pair, vs, cache.get({tested, colors}, compile)));
	assert(!fs.layout.texture_samplers && vs.layout.constant_offsets.empty() && fs.layout.constant_offsets.empty());
}

void test_pair()
{
	auto positions = vertex(RSX_VEC_OPCODE_MOV);
	positions[3] &= ~1u;
	append(positions, vertex(RSX_VEC_OPCODE_MOV, 7, 8));
	auto sample = fragment(RSX_FP_OPCODE_TEX);
	sample[0] ^= guest(3);
	append(sample, fragment(RSX_FP_OPCODE_MUL, 0, 0x1c804, fc));
	append(sample, {0xffffffff, 0x0000803f, 0, 0});
	const program vertex_key(vp, positions), fragment_key(fp, sample);
	const auto vert = vertex_key.translate();
	const auto frag = fragment_key.translate();
	assert(vert.error.empty() && frag.error.empty());
	assert(vert.layout.vertex_inputs == 0x101 && vert.layout.varyings == 16 && frag.layout.varyings == 16);
	assert(frag.layout.fragment_outputs == 1 && frag.layout.texture_samplers == (1 << 5));
	assert(frag.layout.constant_offsets == words{32} && bindings::constant_buffer == 0 && bindings::fragment_remap_buffer == 1);
	assert(vert.source == R"msl(#include <metal_stdlib>
using namespace metal;
struct Attributes {
    float4 a0 [[attribute(0)]];
    float4 a8 [[attribute(8)]];
};
struct Varyings {
    float4 position [[position]];
    float4 v4 [[user(v4)]];
};
vertex Varyings rsx_vertex(Attributes attrs [[stage_in]], constant float4x4& viewport [[buffer(2)]])
{
    Varyings result;
    result.v4 = float4(0.0f, 0.0f, 0.0f, 1.0f);
    float4 cc0 = float4(0.0f); float4 cc1 = float4(0.0f); int4 a0 = int4(0); int4 a1 = int4(0);
    result.position = attrs.a0;
    result.v4 = attrs.a8;
    result.position = result.position * viewport;
    return result;
}
)msl");
	assert(frag.source == R"msl(#include <metal_stdlib>
using namespace metal;
struct Varyings {
    float4 v4 [[user(v4)]];
};
inline float4 rsx_remap(float4 texel, uchar4 channels)
{
    if (all(channels == uchar4(0, 1, 2, 3))) return texel;
    const float lanes[6] = {texel.r, texel.g, texel.b, texel.a, 0.0f, 1.0f};
    return float4(lanes[channels.x], lanes[channels.y], lanes[channels.z], lanes[channels.w]);
}
struct Colors { float4 color [[color(0)]]; };
fragment Colors rsx_fragment(Varyings values [[stage_in]], constant float4* constants [[buffer(0)]], constant uchar4* remaps [[buffer(1)]], texture2d<float> tex5 [[texture(5)]], sampler samp5 [[sampler(5)]])
{
    float4 r1 = float4(0.0f);
    float4 r0 = float4(0.0f);
    r1 = rsx_remap(tex5.sample(samp5, (values.v4).xy), remaps[5]);
    r0 = (r1 * constants[0]);
    return Colors{r0};
}
)msl");
	auto config = fp;
	config.textures = {};
	rejected(config, sample);
	assert(program(config, sample).hash() != fragment_key.hash());
	config.textures.fill(texture_dimension_2d);
	assert(program(config, sample) == fragment_key);
	config.texcoord_2d = 1;
	assert(program(config, sample).translate().error.empty());
	rejected(config, fragment(RSX_FP_OPCODE_MOV));
	config.fragment_control |= CELL_GCM_SHADER_CONTROL_DEPTH_EXPORT;
	rejected(config, sample);
	rejected({stage::vertex}, positions);
	assert(program({stage::vertex}, positions).hash() != vertex_key.hash());

	function_cache<int> cache;
	u32 calls = 0;
	auto compile = [&](stage type, const std::string& source, std::string&)
	{
		++calls;
		assert(source == (type == stage::vertex ? vert.source : frag.source));
		return 1;
	};
	const auto& vs = cache.get(vertex_key, compile);
	const auto& fs = cache.get(fragment_key, compile);
	sample.back() = 1234;
	append(sample, fragment(RSX_FP_OPCODE_KIL));
	assert(program(fp, sample) == fragment_key && &cache.get({fp, sample}, compile) == &fs && calls == 2);
	mtl::framebuffer bound{};
	assert(!mtl::prepare_targets(bound));
	bound[0] = {rsx::constants::local_mem_base, 16, 4, 1, rsx::surface_color_format::a8r8g8b8};
	auto pair = mtl::prepare_targets(bound);
	assert(pair && !bind_shaders(*pair, vs, fs));
	assert(!bind_shaders(*pair, vs, fs, 1 << 4));
	assert(bind_shaders(*pair, vs, fs, 1 << 5));
	auto both = fragment(RSX_FP_OPCODE_TEX);
	both[0] ^= guest((5 << 17) | 3);
	auto project = fragment(RSX_FP_OPCODE_TXP);
	project[0] ^= guest((5 ^ 15) << 17);
	append(both, project);
	config = fp;
	config.textures = {};
	config.textures[0] = config.textures[15] = texture_dimension_2d;
	const auto& multi = cache.get({config, both}, [](stage, const std::string& source, std::string&)
	{
		assert(source.find("tex0 [[texture(0)]], sampler samp0 [[sampler(0)]]") != std::string::npos);
		assert(source.find("tex15 [[texture(15)]], sampler samp15 [[sampler(15)]]") != std::string::npos);
		assert(source.find("rsx_remap(tex0.sample(samp0, (values.v4).xy), remaps[0])") != std::string::npos);
		assert(source.find("rsx_remap(tex15.sample(samp15, (values.v4).xy / (values.v4).w), remaps[15])") != std::string::npos);
		return 1;
	});
	assert(multi.layout.texture_samplers == 0x8001 && bind_shaders(*pair, vs, multi, 0x8001));
	assert(!bind_shaders(*pair, vs, multi, 1) && !bind_shaders(*pair, vs, multi, 0x8000));
	config.textures[15] = {};
	rejected(config, both);
	config = fp;
	config.texcoord_2d = 1;
	rejected(config, fragment(RSX_FP_OPCODE_TXP));
	assert(program(config, fragment(RSX_FP_OPCODE_TXP, 4, fin & ~(3u << 15))).translate().error.empty());
	for (u32 opcode : {RSX_FP_OPCODE_TXL, RSX_FP_OPCODE_TXB})
	{
		auto code = fragment(opcode, 4, fin, fc);
		rejected(config, code);
		append(code, {0, 0, 0, 0});
		const auto result = program(config, code).translate();
		assert(result.error.empty() && result.layout.texture_samplers == (1 << 5) && result.layout.constant_offsets == words{16});
		const std::string modifier = opcode == RSX_FP_OPCODE_TXL ? "level" : "bias";
		assert(result.source.find("tex5.sample(samp5, (values.v4).xy, " + modifier + "((constants[0]).x))") != std::string::npos);
		rejected({stage::fragment, 0, fp.fragment_control}, code);
		rejected(config, fragment(opcode, 4, fin, fin | (2u << 9)));
		rejected(config, fragment(opcode, 4, fin, 0));
		assert(program(config, fragment(opcode, 4, fin, fin | (1u << 9))).translate().error.empty());
	}
	const auto& plain = cache.get({fp, fragment(RSX_FP_OPCODE_MOV)}, [](stage, const std::string&, std::string&) { return 1; });
	assert(bind_shaders(*pair, vs, plain) && pair->vertex_shader == vs.id && pair->fragment_shader == plain.id && plain.id != fs.id);
	assert(pair->vertex_inputs == 0x101 && bindings::vertex_buffer == 1 && bindings::viewport_buffer == 2);
	assert(pair->colors[0] == mtl::pixel_format::bgra8 && pair->depth == mtl::pixel_format::invalid);
	assert(!bind_shaders(*pair, fs, plain));
	auto mismatch = plain;
	mismatch.layout.varyings |= 2;
	assert(!bind_shaders(*pair, vs, mismatch));
	const auto& bad = cache.get({fp, fragment(RSX_FP_OPCODE_KIL)}, compile);
	assert(!bad.resource && !bad.error.empty() && calls == 2 && !bind_shaders(*pair, vs, bad));
	std::array<u32, 4> packed{};
	assert(pack_constants(stage::fragment, fs.layout.constant_offsets, std::as_bytes(std::span(sample)), packed));
	assert((packed == std::array<u32, 4>{0xffffffff, 0x00003f80, 0, guest(1234)}));
	assert(!pack_constants(stage::fragment, fs.layout.constant_offsets, std::as_bytes(std::span(sample).first(11)), packed));
	const words constants{1,2,3,4,5,6,7,8};
	std::array<u32, 8> rows{};
	assert(pack_constants(stage::vertex, words{16,0}, std::as_bytes(std::span(constants)), rows));
	assert((rows == std::array<u32, 8>{5,6,7,8,1,2,3,4}));
	assert(!pack_constants(stage::vertex, words{1,0}, std::as_bytes(std::span(constants)), rows));
	assert(!pack_constants(stage::vertex, words{0}, std::as_bytes(std::span(constants)), rows));
}

void test_gradients()
{
	auto config = fp;
	config.texcoord_2d = 1;
	const u32 swapped = fin ^ (1u << 9) ^ (1u << 11);
	auto code = fragment(RSX_FP_OPCODE_TXD, 4, fin, fc | (1u << 18), swapped | (1u << 17));
	rejected(config, code);
	append(code, {0, 0, 0, 0});
	const program key(config, code);
	const auto result = key.translate();
	assert(result.error.empty() && result.layout.texture_samplers == 1 << 5 && result.layout.constant_offsets == words{16});
	assert(result.source.find("rsx_remap(tex5.sample(samp5, (values.v4).xy, gradient2d((fabs(constants[0])).xy, ((-values.v4.yxzw)).xy)), remaps[5])") != std::string::npos);
	code.back() = 0xffffffff;
	assert(program(config, code) == key);
	config.textures = {};
	assert(program(config, code).hash() != key.hash());
	rejected(config, code);
	config.textures[5] = texture_dimension_2d;
	for (u32 operand : {1, 2, 3})
	{
		auto bad = fragment(RSX_FP_OPCODE_TXD);
		bad[operand] |= guest(2u << 11);
		rejected(config, bad);
	}
	for (u32 operand : {2, 3})
	{
		auto partial = fragment(RSX_FP_OPCODE_MOV, 1);
		partial[0] ^= guest(3 | 0x1c00);
		auto sample = fragment(RSX_FP_OPCODE_TXD);
		sample[operand] = guest(0x1c804);
		append(partial, sample);
		rejected(config, partial);
		partial[4 + operand] = guest(4);
		assert(program(config, partial).translate().error.empty());
	}
	auto literal = fragment(RSX_FP_OPCODE_TXD, 4, fin, fin, fc);
	rejected(config, literal);
	append(literal, {1, 2, 3, 4});
	assert(program(config, literal).translate().layout.constant_offsets == words{16});
}

void test_typed_sampling()
{
	function_cache<int> cache;
	int compiles = 0;
	const auto compile = [&](stage, const std::string&, std::string&) { return ++compiles; };
	const auto sample = fragment(RSX_FP_OPCODE_TEX);
	const auto& flat = cache.get({fp, sample}, compile);
	assert(flat.resource == 1);
	for (const auto dimension : {texture_dimension_cubemap, texture_dimension_3d})
	{
		auto config = fp;
		config.textures[5] = dimension;
		const auto& typed = cache.get({config, sample}, compile);
		assert(typed.resource && typed.id != flat.id && typed.key.hash() != flat.key.hash());
		config.textures[15] = texture_dimension_cubemap;
		assert(&cache.get({config, sample}, compile) == &typed);
		const std::string suffix = dimension == texture_dimension_cubemap ? "cube" : "3d";
		for (u32 opcode : {RSX_FP_OPCODE_TEX, RSX_FP_OPCODE_TXP, RSX_FP_OPCODE_TXL, RSX_FP_OPCODE_TXB, RSX_FP_OPCODE_TXD})
		{
			const auto result = program(config, fragment(opcode)).translate();
			assert(result.error.empty() && result.layout.texture_samplers == 1 << 5);
			assert(result.source.find("texture" + suffix + "<float> tex5 [[texture(5)]], sampler samp5 [[sampler(5)]]") != std::string::npos);
			assert(result.source.find("tex15") == std::string::npos);
			std::string coords = "(values.v4).xyz";
			if (opcode == RSX_FP_OPCODE_TXP) coords += " / (values.v4).w";
			if (opcode == RSX_FP_OPCODE_TXL) coords += ", level((values.v4).x)";
			if (opcode == RSX_FP_OPCODE_TXB) coords += ", bias((values.v4).x)";
			if (opcode == RSX_FP_OPCODE_TXD) coords += ", gradient" + suffix + "((values.v4).xyz, (values.v4).xyz)";
			assert(result.source.find("r0 = rsx_remap(tex5.sample(samp5, " + coords + "), remaps[5]);") != std::string::npos);
		}
		auto literal = fragment(RSX_FP_OPCODE_TXD, 4, fin, fc | (1u << 18), (fin ^ (2u << 9) ^ (2u << 13)) | (1u << 17));
		rejected(config, literal);
		append(literal, {1, 2, 3, 4});
		const auto result = program(config, literal).translate();
		assert(result.layout.constant_offsets == words{16});
		assert(result.source.find("gradient" + suffix + "((fabs(constants[0])).xyz, ((-values.v4.zyxw)).xyz)") != std::string::npos);
		auto partial = fragment(RSX_FP_OPCODE_MOV, 1);
		partial[0] ^= guest(3 | 0x1800);
		constexpr u32 temp = 0x1c804;
		for (u32 operand : {1, 2, 3})
		{
			auto code = partial;
			auto gradient = fragment(RSX_FP_OPCODE_TXD);
			gradient[operand] = guest(temp | (operand == 1 ? 7u << 18 : 0));
			append(code, gradient);
			rejected(config, code);
			assert(program(fp, code).translate().error.empty());
			code[4 + operand] &= ~guest(3u << 13);
			assert(program(config, code).translate().error.empty());
		}
		partial[0] |= guest(0x800);
		append(partial, fragment(RSX_FP_OPCODE_TXP, 4, temp));
		rejected(config, partial);
		partial[5] &= ~guest(3u << 15);
		assert(program(config, partial).translate().error.empty());
		config.texcoord_2d = 1;
		rejected(config, sample);
		const u32 xyxw = fin & ~(3u << 13);
		assert(program(config, fragment(RSX_FP_OPCODE_TXL, 4, xyxw, fin)).translate().error.empty());
		rejected(config, fragment(RSX_FP_OPCODE_TXD, 4, xyxw, xyxw, fin));
		assert(program(config, fragment(RSX_FP_OPCODE_TXD, 4, xyxw, xyxw, xyxw)).translate().error.empty());
	}
	assert(compiles == 3 && &cache.get({fp, sample}, compile) == &flat);
	auto config = fp;
	config.textures[0] = texture_dimension_cubemap;
	config.textures[15] = texture_dimension_3d;
	auto mixed = fragment(RSX_FP_OPCODE_TXD);
	mixed[0] ^= guest((5 << 17) | 3);
	auto middle = sample;
	middle[0] ^= guest(5);
	append(mixed, middle);
	auto last = fragment(RSX_FP_OPCODE_TXD);
	last[0] ^= guest((5 ^ 15) << 17);
	append(mixed, last);
	const auto result = program(config, mixed).translate();
	assert(result.error.empty() && result.layout.texture_samplers == 0x8021);
	assert(result.source.find("texturecube<float> tex0 [[texture(0)]]") != std::string::npos);
	assert(result.source.find("texture2d<float> tex5 [[texture(5)]]") != std::string::npos);
	assert(result.source.find("texture3d<float> tex15 [[texture(15)]]") != std::string::npos);
	assert(result.source.find("tex0.sample(samp0, (values.v4).xyz, gradientcube(") != std::string::npos);
	assert(result.source.find("tex5.sample(samp5, (values.v4).xy), remaps[5]") != std::string::npos);
	assert(result.source.find("tex15.sample(samp15, (values.v4).xyz, gradient3d(") != std::string::npos);
	config.textures[15] = {};
	rejected(config, mixed);
	config.textures[15] = static_cast<rsx::texture_dimension_extended>(255);
	rejected(config, mixed);
}

words vertex_temp(u32 opcode, u32 reg, u32 source = vin)
{
	auto code = vertex(opcode, 31, 3, source);
	D0 control{code[0]};
	control.vec_result = 0;
	control.dst_tmp = reg;
	code[0] = control.HEX;
	code[3] &= ~1u;
	return code;
}

void test_vp_indexing()
{
	for (u32 reg : {0, 1})
	{
		for (u32 lane = 0; lane < 4; ++lane)
		{
			auto address = vertex_temp(RSX_VEC_OPCODE_ARL, reg, 0x10002);
			address[0] |= 1 << 21;
			address[3] = (address[3] & ~0x1e000u) | (1u << (16 - lane));
			auto load = vertex(RSX_VEC_OPCODE_MOV, 0, 0, vc);
			load[0] |= (reg << 24) | lane;
			load[1] |= 1023 << 12;
			load[3] |= 2;
			rejected(vp, load);
			auto code = address;
			append(code, load);
			const auto result = program(vp, code).translate();
			const auto name = "a" + std::to_string(reg) + "." + "xyzw"[lane];
			assert(result.error.empty() && result.layout.vertex_inputs == 8);
			assert(result.source.find(name + " = (trunc((-fabs(attrs.a3.xxxx))))") != std::string::npos);
			assert(result.source.find("result.position = rsx_indexed(constants, " + name + ", 1023u);") != std::string::npos);
			assert(result.source.find("(uint(int(address)) + base) & 511u;") != std::string::npos);
			assert(result.source.find("return index < 468u ? constants[index] : float4(0.0f);") != std::string::npos);
			assert(result.source.find("address < 2147483648.0f") < result.source.find("int(address)"));
			code[4] ^= 1;
			rejected(vp, code);
			code[4] ^= 1 | (1 << 24);
			rejected(vp, code);
			auto overwrite = vertex_temp(RSX_VEC_OPCODE_ARL, reg);
			append(overwrite, address);
			load[0] ^= 1;
			append(overwrite, load);
			rejected(vp, overwrite);
		}
	}
	auto mixed = vertex_temp(RSX_VEC_OPCODE_MOV, 0, vc);
	mixed[1] |= 467 << 12;
	append(mixed, vertex_temp(RSX_VEC_OPCODE_ARL, 1));
	auto add = vertex(RSX_VEC_OPCODE_ADD, 0, 0, vin - 1, vin, vc);
	add[0] |= 1 << 24;
	add[1] |= 468 << 12;
	add[3] |= 2;
	append(mixed, add);
	const auto result = program(vp, mixed).translate();
	assert(result.source.find("r0 = constants[467];") != std::string::npos);
	assert(result.source.find("(r0 + rsx_indexed(constants, a1.x, 468u))") != std::string::npos);
	const auto& offsets = result.layout.constant_offsets;
	assert(offsets.size() == 468);
	for (u32 index = 0; index < offsets.size(); ++index) assert(offsets[index] == index * 16);
	words store(512 * 4, 0xbaadf00d), packed(468 * 4);
	for (u32 index = 0; index < packed.size(); ++index) store[index] = index;
	assert(pack_constants(stage::vertex, offsets, std::as_bytes(std::span(store)), packed));
	assert(std::equal(packed.begin(), packed.end(), store.begin()));
	assert(!pack_constants(stage::vertex, offsets, std::as_bytes(std::span(store).first(packed.size() - 1)), packed));
	for (u32 reg : {2, 32, 63})
	{
		auto bad = vertex_temp(RSX_VEC_OPCODE_ARL, reg);
		append(bad, vertex(RSX_VEC_OPCODE_MOV));
		rejected(vp, bad);
	}
	for (u32 flag : {1u << 26, 1u << 27, 1u << 29})
	{
		auto bad = mixed;
		bad[4] |= flag;
		rejected(vp, bad);
	}
	auto scalar = vertex(RSX_VEC_OPCODE_NOP, 0, 0, vin, vin, vc);
	scalar[0] &= ~(1u << 30);
	scalar[1] |= (RSX_SCA_OPCODE_MOV << 27) | (511 << 12);
	scalar[3] |= (15 << 17) | 2;
	auto code = vertex_temp(RSX_VEC_OPCODE_ARL, 0);
	append(code, scalar);
	assert(program(vp, code).translate().source.find("float4((rsx_indexed(constants, a0.x, 511u)).x)") != std::string::npos);
}

void test_vp_predicate()
{
	constexpr const char* operators[] = {"", " < ", " == ", " <= ", " > ", " != ", " >= "};
	for (u32 reg : {0, 1})
	{
		auto start = vertex_temp(RSX_VEC_OPCODE_MOV, 63);
		start[0] |= (1u << (reg ? 29 : 14)) | (reg << 25);
		start[3] &= ~(7u << 13);
		append(start, vertex_temp(RSX_VEC_OPCODE_STR, 2));
		for (u32 cond = 1; cond <= 6; ++cond)
		{
			auto update = vertex_temp(RSX_VEC_OPCODE_MOV, 2);
			update[0] = (update[0] & ~(7u << 10)) | (cond << 10) | (1 << 13) | (reg << 25);
			update[3] &= ~(1u << 13);
			auto code = start;
			append(code, update);
			append(code, vertex(RSX_VEC_OPCODE_MOV, 0, 0, 0x1b09));
			const auto result = program(vp, code).translate();
			const auto name = "cc" + std::to_string(reg);
			assert(result.source.find(name + ".x = (attrs.a3).x;") != std::string::npos);
			assert(result.source.find("r2.xyz = (select(r2, attrs.a3, " + name + ".xxxx" + operators[cond] + "float4(0.0f))).xyz;") != std::string::npos);
			for (u32 toggle : {1u << 8, 1u << 25, 1u << 13, 1u << 14, cond << 10})
			{
				auto bad = code;
				bad[8] ^= toggle;
				rejected(vp, bad);
			}
			code[7] &= ~(1u << 16);
			rejected(vp, code);
		}
		auto position = vertex(RSX_VEC_OPCODE_MOV);
		position[0] = (position[0] & ~(7u << 10)) | (4 << 10) | (1 << 13) | (reg << 25);
		auto code = start;
		append(code, position);
		rejected(vp, code);
		auto initial = vertex(RSX_VEC_OPCODE_STR);
		initial[3] &= ~1u;
		append(start, initial);
		append(start, position);
		assert(program(vp, start).translate().source.find("result.position = select(result.position, attrs.a0, cc") != std::string::npos);
		start[12] &= ~(63u << 15);
		rejected(vp, start);
	}
}

void test_instructions()
{
	for (u32 opcode = 1; opcode < 32; ++opcode)
	{
		const bool accepted = opcode <= RSX_VEC_OPCODE_SSG && opcode != RSX_VEC_OPCODE_ARL;
		assert(program(vp, vertex(opcode)).translate().error.empty() == accepted);
		auto scalar = vertex(RSX_VEC_OPCODE_MOV);
		scalar[1] |= opcode << 27;
		rejected(vp, scalar);
		scalar = vertex(RSX_VEC_OPCODE_NOP, 0, 2, vin, vin, vc);
		scalar[0] &= ~(1u << 30);
		scalar[1] |= (opcode << 27) | (6 << 12);
		scalar[3] |= 15 << 17;
		const auto result = program(vp, scalar).translate();
		assert(result.error.empty() == (opcode == 1 || opcode == 2 || opcode == 4 || (opcode >= 13 && opcode <= 16)));
		if (result.error.empty()) assert(!result.layout.vertex_inputs && result.layout.constant_offsets == words{96});
		if (opcode == RSX_SCA_OPCODE_RCP) assert(result.source.find("result.position = float4(1.0f / (constants[0]).x);") != std::string::npos);
	}
	for (u32 opcode = 1; opcode < 128; ++opcode)
	{
		const bool accepted = opcode <= 17 || (opcode >= 21 && opcode <= 29) || (opcode >= 31 && opcode <= 37) ||
			opcode == RSX_FP_OPCODE_DP2A || opcode == RSX_FP_OPCODE_TXL || opcode == RSX_FP_OPCODE_TXB ||
			opcode == RSX_FP_OPCODE_DP2 || opcode == RSX_FP_OPCODE_DIV;
		assert(program(fp, fragment(opcode)).translate().error.empty() == accepted);
	}
	auto matrix = vertex(RSX_VEC_OPCODE_NOP);
	matrix[3] &= ~1u;
	for (u32 lane = 0; lane < 4; ++lane)
	{
		auto dot = vertex(RSX_VEC_OPCODE_DP4, 0, 3, vin, vc);
		dot[1] |= (12 + lane) << 12;
		dot[3] = (dot[3] & ~0x1e001u) | (1u << (16 - lane)) | (lane == 3);
		append(matrix, dot);
	}
	const auto transform = program(vp, matrix).translate();
	assert(transform.layout.constant_offsets == words({192, 208, 224, 240}));
	assert(transform.source.find("result.position.z = (float4(dot(attrs.a3, constants[2]))).z;") != std::string::npos);
	auto add = vertex(RSX_VEC_OPCODE_ADD, 0, 1, 0x10002, vin, vc);
	add[0] |= (1 << 21) | (1 << 26);
	assert(program(vp, add).translate().source.find("saturate(((-fabs(attrs.a1.xxxx)) + constants[0]))") != std::string::npos);
	add[1] |= 468 << 12;
	rejected(vp, add);
	auto temp = vertex(RSX_VEC_OPCODE_MOV);
	temp[0] &= ~(63u << 15);
	temp[3] &= ~1u;
	append(temp, vertex(RSX_VEC_OPCODE_MAD, 0, 2, 0x1b01, vc, vin));
	assert(program(vp, temp).translate().source.find("fma(r0, constants[0], attrs.a2)") != std::string::npos);
	auto color = fragment(RSX_FP_OPCODE_ADD, 1, fin, fc);
	append(color, {0, 0, 0, 0});
	assert(program(fp, color).translate().source.find("(saturate(values.v1) + constants[0])") != std::string::npos);
	color[0] |= guest(1 << 7);
	rejected(fp, color);
	assert(program({stage::fragment}, color).translate().source.find("float4(half4((saturate(values.v1) + constants[0])))") != std::string::npos);
	auto nop = fragment(RSX_FP_OPCODE_NOP, 0, fin, fin, fc);
	nop[0] &= ~guest(1);
	append(nop, fragment(RSX_FP_OPCODE_KIL));
	append(nop, fragment(RSX_FP_OPCODE_DP3, 4, fc, fc));
	append(nop, {0, 0, 0, 0});
	const auto dot = program(fp, nop).translate();
	assert(dot.layout.constant_offsets == words{48} && dot.source.find("dot((constants[0]).xyz, (constants[0]).xyz)") != std::string::npos);
	// Conditional VP: cond-update writes cc0, a predicated MOV selects per lane.
	auto cond = vertex(RSX_VEC_OPCODE_MOV);
	cond[0] = (cond[0] & ~(63u << 15)) | (1u << 14);
	cond[3] &= ~1u;
	auto predicated = vertex(RSX_VEC_OPCODE_MOV);
	predicated[0] = (predicated[0] & ~(7u << 10)) | (4u << 10) | (1u << 13);
	append(cond, predicated);
	const auto conditional = program(vp, cond).translate();
	assert(conditional.error.empty());
	assert(conditional.source.find("cc0 = attrs.a0;") != std::string::npos);
	assert(conditional.source.find("result.position = select(result.position, attrs.a0, cc0.xxxx > float4(0.0f));") != std::string::npos);
	// ARL plus indexed constant read wraps at 512 over the full constant file.
	auto arl = vertex(RSX_VEC_OPCODE_ARL);
	arl[0] &= ~((63u << 15) | (1u << 30));
	arl[3] &= ~1u;
	auto indexed = vertex(RSX_VEC_OPCODE_MOV, 0, 0, vc);
	indexed[1] |= 6u << 12;
	indexed[3] |= 1u << 1;
	append(arl, indexed);
	const auto indirect = program(vp, arl).translate();
	assert(indirect.error.empty() && indirect.layout.indexed_constants && indirect.layout.constant_offsets.size() == 468);
	assert(indirect.source.find("a0 = int4(floor(attrs.a0));") != std::string::npos);
	assert(indirect.source.find("constants[(uint(a0.x + 6) & 511u)]") != std::string::npos);
}

void test_precision_and_lanes()
{
	constexpr u32 temp = fin - 1;
	auto half = fragment(RSX_FP_OPCODE_MOV);
	half[0] ^= guest(1 | (2 << 1) | (1 << 7) | (1 << 22));
	const u32 half2 = temp | (1 << 8) | (2 << 2);
	auto mixed = half;
	append(mixed, fragment(RSX_FP_OPCODE_DDX, 4, half2));
	const auto result = program(fp, mixed).translate();
	assert(result.source.find("h2 = float4(half4(values.v4));") != std::string::npos);
	assert(result.source.find("r0 = dfdx(h2);") != std::string::npos);
	auto full = fragment(RSX_FP_OPCODE_MOV);
	full[0] ^= guest(1);
	auto high_half = fragment(RSX_FP_OPCODE_MOV);
	high_half[0] ^= guest(1 | 2 | (1 << 7) | (14 << 9));
	append(full, high_half);
	mixed = full;
	append(mixed, fragment(RSX_FP_OPCODE_NOP));
	rejected(fp, mixed);
	mixed = full;
	append(mixed, fragment(RSX_FP_OPCODE_DDX, 4, 0));
	assert(program(fp, mixed).translate().source.find("dfdx(r0.xxxx)") != std::string::npos);
	append(full, fragment(RSX_FP_OPCODE_DDX, 4, 0x15400));
	rejected(fp, full);
	auto overwrite = fragment(RSX_FP_OPCODE_MOV);
	overwrite[0] ^= guest(1 | 2 | (14 << 9));
	append(half, overwrite);
	mixed = half;
	append(mixed, fragment(RSX_FP_OPCODE_MOV, 4, half2));
	rejected(fp, mixed);
	append(half, fragment(RSX_FP_OPCODE_DDY, 4, 0x1fe00 | (half2 & 0x1ff)));
	assert(program(fp, half).translate().source.find("dfdy(h2.wwww)") != std::string::npos);
	auto packed = fragment(RSX_FP_OPCODE_PK2);
	packed[0] ^= guest(1 | 2);
	append(packed, fragment(RSX_FP_OPCODE_UP2, 4, temp | 4));
	const auto unpack = program(fp, packed).translate();
	assert(unpack.source.find("as_type<float>(half2((values.v4).xy))") != std::string::npos);
	assert(unpack.source.find("as_type<half2>((r1).x).xyxy") != std::string::npos);
	packed[5] |= guest(1 << 17);
	rejected(fp, packed);
	for (const auto opcode : {RSX_FP_OPCODE_DP2, RSX_FP_OPCODE_DP2A, RSX_FP_OPCODE_PK2, RSX_FP_OPCODE_RSQ,
		RSX_FP_OPCODE_DDX, RSX_FP_OPCODE_DDY, RSX_FP_OPCODE_SGT})
	{
		auto code = overwrite;
		append(code, fragment(opcode, 4, temp | 4));
		assert(program(fp, code).translate().error.empty() == (opcode == RSX_FP_OPCODE_RSQ));
	}
	auto math = fragment(RSX_FP_OPCODE_DP2A, 4, fin, fin, fc);
	append(math, {0, 0, 0, 0});
	assert(program(fp, math).translate().source.find("dot((values.v4).xy, (values.v4).xy) + (constants[0]).x") != std::string::npos);
}

void test_alpha()
{
	const auto color = fragment(RSX_FP_OPCODE_MOV);
	const program plain(fp, color);
	const auto compile = [](stage, const std::string&, std::string&) { return 1; };
	function_cache<int> cache;
	const auto& disabled = cache.get(plain, compile);
	auto config = fp;
	constexpr const char* comparisons[] = {"", " < ", " == ", " <= ", " > ", " != ", " >= ", ""};
	for (u32 index = 0; index < 8; ++index)
	{
		config.alpha = {true, static_cast<rsx::comparison_function>(CELL_GCM_NEVER + index), 123, false};
		const program key(config, color);
		const auto result = key.translate();
		assert(result.error.empty() && key != plain && key.hash() != plain.hash());
		const auto& entry = cache.get(key, compile);
		assert(entry.id == disabled.id + index + 1 && &entry == &cache.get(key, compile));
		const auto& source = result.source;
		assert(source.find("return Colors{r0};") != std::string::npos);
		if (!index) assert(source.find("    discard_fragment();\n    return Colors") != std::string::npos);
		else if (index == 7) assert(source.find("discard_fragment") == std::string::npos);
		else
		{
			assert(source.find("max(floor(fma(as_type<float>(as_type<uint>(r0.a) & 0xfffff000u), 255.0f, 0.5f)), 0.0f)") != std::string::npos);
			assert(source.find(std::string("if (!(alpha_units") + comparisons[index] + "123.0f)) discard_fragment();") != std::string::npos);
		}
	}
	config.alpha = {true, rsx::comparison_function::greater_or_equal, 0, false};
	const program first(config, color);
	config.alpha.reference = 255;
	const program last(config, color);
	config.alpha.round_output = true;
	const program rounded(config, color);
	assert(first.hash() != last.hash() && last.hash() != rounded.hash());
	assert(cache.get(first, compile).id != cache.get(last, compile).id && cache.get(last, compile).id != cache.get(rounded, compile).id);
	assert(first.translate().source.find("alpha_units >= 0.0f") != std::string::npos);
	assert(rounded.translate().source.find("r0 = units / 255.0f;\n    if (!(units.a >= 255.0f)) discard_fragment();") != std::string::npos);
	auto half = color;
	half[0] |= guest(1 << 7);
	config.fragment_control = 0;
	assert(program(config, half).translate().source.find("h0 = float4(half4(units) / half(255.0f));\n    if (!(h0.a >= 255.0f / 255.0f))") != std::string::npos);
	config.alpha.round_output = false;
	assert(program(config, half).translate().source.find("as_type<uint>(h0.a)") != std::string::npos);
	config.alpha.func = static_cast<rsx::comparison_function>(0x208);
	rejected(config, half);
	config = vp;
	config.alpha.enabled = true;
	rejected(config, vertex(RSX_VEC_OPCODE_MOV));
}

words flow(u32 opcode, u32 condition, u32 alternative = 0, u32 end = 0)
{
	return {guest((1 << 30) | ((opcode & 63) << 24)), guest(condition), guest(((opcode >> 6) << 31) | alternative), guest(end)};
}

void test_loops()
{
	constexpr u32 always = 7 << 18, lt = 1 << 18, gt = 4 << 18;
	auto init = fragment(RSX_FP_OPCODE_MOV);
	init[0] ^= guest(1 | (1 << 8));
	auto step = fragment(RSX_FP_OPCODE_ADD, 4, fin - 1, fc);
	step[0] ^= guest(1 | (1 << 8));
	append(step, {0, 0, 0, 0});
	const auto end = fragment(RSX_FP_OPCODE_NOP);
	for (u32 opcode : {RSX_FP_OPCODE_LOOP, RSX_FP_OPCODE_REP})
	{
		auto code = init;
		append(code, flow(opcode, lt, (3 << 2) | (6 << 10) | (255 << 19), 20));
		append(code, step);
		append(code, flow(RSX_FP_OPCODE_BRK, gt));
		append(code, end);
		const auto result = program(fp, code).translate();
		assert(result.error.empty() && result.layout.constant_offsets == words{48});
		assert(result.source.find("if (any(cc0.xxxx < float4(0.0f))) for (uint iteration = 0u; iteration < 3u; ++iteration) {") != std::string::npos);
		assert(result.source.find("r0 = (r0 + constants[0]);\n    cc0 = r0;\n    if (any(cc0.xxxx > float4(0.0f))) break;\n    }\n    return Colors{r0};") != std::string::npos);
		for (u32 target : {0u, 4u, 8u, 12u, 15u, 16u, 24u, 1024u, ~0u})
		{
			auto bad = code;
			bad[7] = guest(target);
			rejected(fp, bad);
		}
		for (const auto& [word, flag] : std::array<std::pair<u32, u32>, 9>{{{4, 1 << 30}, {4, 1 << 8}, {5, 1u << 31},
			{6, 1 << 18}, {11, 1 << 30}, {16, 1u << 31}, {17, 1u << 31}, {18, 1}, {19, 4}}})
		{
			auto bad = code;
			bad[word] ^= guest(flag);
			rejected(fp, bad);
		}
		for (u32 count : {0, 1, 64, 65, 255})
		{
			code[6] = guest((1u << 31) | (count << 2));
			assert(program(fp, code).translate().error.empty() == (count <= 64));
		}
		for (u32 op : {RSX_FP_OPCODE_TEX, RSX_FP_OPCODE_TXP, RSX_FP_OPCODE_TXB, RSX_FP_OPCODE_DDX, RSX_FP_OPCODE_DDY, RSX_FP_OPCODE_TXD, RSX_FP_OPCODE_TXL})
		{
			auto sample = init;
			append(sample, flow(opcode, always, 8, 12));
			auto body = fragment(op);
			body[0] ^= guest(1);
			append(sample, body);
			append(sample, end);
			if (op == RSX_FP_OPCODE_TXD || op == RSX_FP_OPCODE_TXL)
				assert(program(fp, sample).translate().layout.texture_samplers == (1 << 5));
			else rejected(fp, sample);
		}
	}
	auto write = fragment(RSX_FP_OPCODE_STR);
	write[0] ^= guest(1);
	auto guaranteed = flow(RSX_FP_OPCODE_REP, always, 8, 8);
	append(guaranteed, write);
	append(guaranteed, end);
	assert(program(fp, guaranteed).translate().error.empty());
	guaranteed[1] = guest(0);
	rejected(fp, guaranteed);
	guaranteed[1] = guest(always);
	guaranteed[2] = guest(1u << 31);
	rejected(fp, guaranteed);
	auto early = flow(RSX_FP_OPCODE_LOOP, always, 8, 12);
	append(early, flow(RSX_FP_OPCODE_BRK, always));
	append(early, write);
	append(early, end);
	rejected(fp, early);
	early[5] = 0;
	assert(program(fp, early).translate().error.empty());
	auto outside = flow(RSX_FP_OPCODE_BRK, always);
	append(outside, fragment(RSX_FP_OPCODE_MOV));
	rejected(fp, outside);
	auto nested = init;
	append(nested, flow(RSX_FP_OPCODE_LOOP, always, 4, 20));
	append(nested, flow(RSX_FP_OPCODE_IFE, lt, 16, 16));
	append(nested, flow(RSX_FP_OPCODE_BRK, always));
	append(nested, flow(RSX_FP_OPCODE_KIL, gt));
	append(nested, fragment(RSX_FP_OPCODE_DDX));
	const auto combined = program(fp, nested).translate().source;
	assert(combined.find("if (true) break;") < combined.find("killed = killed ||"));
	assert(combined.find("killed = killed ||") < combined.find("dfdx(values.v4)"));
	assert(combined.find("dfdx(values.v4)") < combined.find("if (killed) discard_fragment();"));
	nested[7] = guest(12);
	rejected(fp, nested);
	nested[7] = guest(20);
	nested[8] = flow(RSX_FP_OPCODE_REP, always)[0];
	rejected(fp, nested);
	auto budget = flow(RSX_FP_OPCODE_LOOP, always, 32 << 2, 8);
	append(budget, write);
	append(budget, flow(RSX_FP_OPCODE_REP, always, 32 << 2, 16));
	append(budget, write);
	append(budget, end);
	assert(program(fp, budget).translate().error.empty());
	budget[10] |= guest(4);
	rejected(fp, budget);
	auto alias = init;
	append(alias, flow(RSX_FP_OPCODE_LOOP, always, 8, 12));
	write[0] |= guest(1 << 7);
	append(alias, write);
	append(alias, fragment(RSX_FP_OPCODE_MOV));
	rejected(fp, alias);
	alias[6] = guest((1u << 31) | 4);
	assert(program(fp, alias).translate().error.empty());
}

void test_flow()
{
	auto config = fp;
	config.fragment_control |= RSX_SHADER_CONTROL_USES_KIL;
	auto compare = fragment(RSX_FP_OPCODE_MOV);
	compare[0] ^= guest(1 | (1 << 8) | (14 << 9) | (1 << 30));
	compare[1] |= guest(1u << 30);
	const u32 lt = (1u << 31) | (1 << 18);
	auto kill = compare;
	append(kill, flow(RSX_FP_OPCODE_KIL, lt));
	append(kill, fragment(RSX_FP_OPCODE_DDY));
	const auto killed = program(config, kill).translate();
	assert(killed.source.find("cc1.x = (values.v4).x;") != std::string::npos);
	assert(killed.source.find("killed = killed || any(cc1.xxxx < float4(0.0f));") != std::string::npos);
	assert(killed.source.find("discard_fragment();") > killed.source.find("dfdy(values.v4)"));
	assert(killed.source.find("discard_fragment();") != std::string::npos);
	config.alpha = {true, rsx::comparison_function::not_equal, 127, false};
	const auto combined = program(config, kill).translate().source;
	assert(combined.find("dfdy(values.v4)") < combined.find("if (killed) discard_fragment();"));
	assert(combined.find("if (killed) discard_fragment();") < combined.find("if (!(alpha_units != 127.0f)) discard_fragment();"));
	assert(combined.find("if (!(alpha_units != 127.0f)) discard_fragment();") < combined.find("return Colors{r0};"));
	kill[5] ^= guest(1 << 21);
	rejected(config, kill);
	kill[5] = guest(1 << 18);
	rejected(config, kill);
	auto init = fragment(RSX_FP_OPCODE_MOV);
	init[0] ^= guest(1 | (1 << 8));
	auto predicated = fragment(RSX_FP_OPCODE_STR);
	predicated[1] = guest((5 << 18) | (0xe4 << 21));
	rejected(fp, predicated);
	append(init, predicated);
	assert(program(fp, init).translate().source.find("select(r0, float4(1.0f), cc0 != float4(0.0f))") != std::string::npos);
	auto code = compare;
	append(code, flow(RSX_FP_OPCODE_IFE, lt, 16, 20));
	auto literal = fragment(RSX_FP_OPCODE_MOV, 4, fc);
	literal[0] ^= guest(1);
	append(code, literal);
	append(code, {0, 0, 0, 0});
	auto other = fragment(RSX_FP_OPCODE_STR);
	other[0] ^= guest(1);
	append(code, other);
	append(code, fragment(RSX_FP_OPCODE_NOP));
	const auto branch = program(fp, code).translate();
	assert(branch.layout.constant_offsets == words{48});
	assert(branch.source.find("if (any(cc1.xxxx < float4(0.0f))) {\n    r0 = constants[0];\n    } else {\n    r0 = float4(1.0f);") != std::string::npos);
	for (const auto& [alternative, end] : std::array<std::pair<u32, u32>, 7>{{{12,20}, {15,20}, {8,20}, {20,16}, {16,24}, {16,~0u}, {20,20}}})
	{
		auto bad = code;
		bad[6] = guest((1u << 31) | alternative);
		bad[7] = guest(end);
		rejected(fp, bad);
	}
	code[16] ^= guest(1 << 9);
	rejected(fp, code);
	for (const auto opcode : {RSX_FP_OPCODE_TEX, RSX_FP_OPCODE_TXB, RSX_FP_OPCODE_DDX, RSX_FP_OPCODE_DDY})
	{
		code[16] = fragment(opcode)[0] ^ guest(1);
		rejected(fp, code);
	}
	code[16] = fragment(RSX_FP_OPCODE_TXL)[0] ^ guest(1);
	assert(program(fp, code).translate().layout.texture_samplers == (1 << 5));
	for (u32 depth : {1, 8, 9})
	{
		auto nested = fragment(RSX_FP_OPCODE_MOV);
		nested[0] ^= guest(1 | (1 << 8));
		const u32 join = (depth + 2) * 4;
		for (u32 level = 0; level < depth; ++level)
			append(nested, flow(RSX_FP_OPCODE_IFE, 4 << 18, join, join));
		append(nested, other);
		append(nested, fragment(RSX_FP_OPCODE_NOP));
		assert(program(fp, nested).translate().error.empty() == (depth <= 8));
		if (depth == 8)
		{
			nested[6] = guest((1u << 31) | (join - 4));
			rejected(fp, nested);
		}
	}
}

void test_rejection()
{
	rejected(vp, {});
	rejected(fp, {0, 1, 2});
	rejected(vp, vertex(RSX_VEC_OPCODE_NOP));
	rejected(fp, fragment(RSX_FP_OPCODE_NOP));
	rejected(vp, vertex(RSX_VEC_OPCODE_MOV, 7));
	rejected(vp, vertex(RSX_VEC_OPCODE_MOV, 0, 0, 1));
	rejected(vp, vertex(RSX_VEC_OPCODE_MOV, 0, 0, vin, 0));
	rejected(fp, fragment(RSX_FP_OPCODE_MOV, 0, fc));
	rejected(fp, fragment(RSX_FP_OPCODE_MOV, 4, 0));
	rejected(fp, fragment(RSX_FP_OPCODE_MOV, 4, 3));
	rejected(fp, fragment(RSX_FP_OPCODE_MOV, 15));
	auto position = vertex(RSX_VEC_OPCODE_MOV);
	position[3] |= 2;
	assert(program(vp, position).translate().layout.indexed_constants);
	position[3] &= ~3u;
	rejected(vp, position);
	auto color = fragment(RSX_FP_OPCODE_MOV);
	for (const auto& [index, bits] : std::array<std::pair<u32, u32>, 7>{{
		{0, 1u << 9}, {0, 1u << 30}, {0, 63u << 1}, {1, 1u << 18}, {2, 1u << 28}, {3, 1u << 30}, {3, 1u << 31}}})
	{
		auto bad = color;
		bad[index] ^= guest(bits);
		rejected(fp, bad);
	}
	words long_fp(fragment_bytes / 4 - 4);
	append(long_fp, color);
	assert(program(fp, long_fp).translate().error.empty());
	long_fp.insert(long_fp.begin(), 4, 0);
	rejected(fp, long_fp);
	words long_vp(rsx::max_vertex_program_instructions * 4);
	append(long_vp, vertex(RSX_VEC_OPCODE_MOV));
	rejected(vp, long_vp);
}

void test_eviction()
{
	function_cache<int> cache;
	int calls = 0;
	const auto load = [&](u32 constant)
	{
		auto code = vertex(RSX_VEC_OPCODE_MOV, 0, 0, vc);
		code[1] |= constant << 12;
		return cache.get({vp, code}, [&](stage, const std::string&, std::string&) { return ++calls; }).resource;
	};
	constexpr int limit = function_cache<int>::limit;
	for (int index = 0; index < limit; ++index) assert(load(index) == index + 1);
	assert(load(0) == 1 && load(limit) == limit + 1);
	assert(load(0) == 1 && load(1) == limit + 2);
	const auto fail = [&](stage, const std::string&, std::string&) { ++calls; return 0; };
	for (int index = 0; index < 2; ++index)
	{
		const auto& failed = cache.get({fp, fragment(RSX_FP_OPCODE_MOV)}, fail);
		assert(!failed.resource && !failed.error.empty());
	}
	assert(calls == limit + 3);
}

int main()
{
	test_color_triangle();
	test_pair();
	test_gradients();
	test_typed_sampling();
	test_vp_indexing();
	test_vp_predicate();
	test_instructions();
	test_precision_and_lanes();
	test_alpha();
	test_flow();
	test_loops();
	test_rejection();
	test_eviction();
}
"""


class MetalLogic(unittest.TestCase):
    def run_driver(self, source, *sources, standard="c++20"):
        compiler = shutil.which("c++")
        if not compiler:
            self.skipTest("no host C++ compiler")
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "metal_logic"
            args = [compiler, f"-std={standard}", "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(EMU / "RSX/MTL"),
                    "-isystem", str(EMU.parent), "-isystem", str(EMU.parents[1]), *sources, "-x", "c++", "-", "-o", str(binary)]
            built = subprocess.run(args, input=source, capture_output=True, text=True, timeout=240)
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_guest_layout_and_bgra_upload(self):
        self.run_driver(SCANOUT_DRIVER)

    def test_surface_binding_cache_and_clear_masks(self):
        self.run_driver(SURFACE_DRIVER)

    def test_overlay_geometry_and_clipping(self):
        self.run_driver(OVERLAY_DRIVER)

    def test_geometry_upload_and_draw_state(self):
        self.run_driver(DRAW_DRIVER, standard="gnu++20")

    def test_metal_depth_stencil_mapping(self):
        renderer = (EMU / "RSX/MTL/MTLGSRender.mm").read_text()
        source = '#include "MTLSurface.h"\n#include <cassert>\n'
        checks = []
        for function, guest, metal, names, values in (
            ("metal_compare", "comparison_function", "MTLCompareFunction",
             ("never", "less", "equal", "less_or_equal", "greater", "not_equal", "greater_or_equal", "always"),
             ("Never", "Less", "Equal", "LessEqual", "Greater", "NotEqual", "GreaterEqual", "Always")),
            ("metal_stencil_op", "stencil_op", "MTLStencilOperation",
             ("keep", "zero", "replace", "incr", "decr", "invert", "incr_wrap", "decr_wrap"),
             ("Keep", "Zero", "Replace", "IncrementClamp", "DecrementClamp", "Invert", "IncrementWrap", "DecrementWrap")),
        ):
            source += f'enum {metal} {{' + ', '.join(metal + value for value in values) + '};\n'
            start = renderer.index(f"std::optional<{metal}> {function}(")
            body, opening = brace_block(renderer, start)
            source += renderer[start:opening] + body + '\n'
            for name, value in zip(names, values):
                checks.append(f"assert({function}(rsx::{guest}::{name}) == {metal}{value});")
            checks.append(f"assert(!{function}(static_cast<rsx::{guest}>(0xffff)));")
        self.run_driver(source + 'int main() {\n' + '\n'.join(checks) + '\n}')

    def test_indexed_constant_bounds(self):
        shader = (EMU / "RSX/MTL/MTLShader.cpp").read_text()
        body, _ = brace_block(shader, shader.index("inline float4 rsx_indexed("))
        self.run_driver(r"""
#include <cassert>
#include <limits>
using uint = unsigned int;
using float4 = float;
float4 load(const float4* constants, float address, uint base)
""" + body + r"""
int main()
{
    float4 store[468];
    for (uint index = 0; index < 468; ++index) store[index] = index + 1;
    for (int offset = -513; offset <= 513; ++offset)
        for (int base = 0; base < 1024; ++base)
        {
            const int index = (offset + base + 1024) % 512;
            assert(load(store, offset, base) == (index < 468 ? index + 1 : 0));
        }
    assert(load(store, -1.75f, 1) == 1 && load(store, 1.75f, 0) == 2);
    assert(load(store, -2147483648.0f, 0) == 1 && load(store, 2147483648.0f, 0) == 0);
    assert(!load(store, std::numeric_limits<float>::quiet_NaN(), 1));
    assert(!load(store, std::numeric_limits<float>::infinity(), 1));
}
""")

    def test_surface_writeback_and_guest_blit(self):
        self.run_driver(TRANSFER_DRIVER)

    def test_texture_decode_sampler_and_cache(self):
        self.run_driver(TEXTURE_DRIVER, standard="gnu++20")

    def test_shader_translation_bindings_and_cache(self):
        self.run_driver(SHADER_DRIVER, str(EMU / "RSX/MTL/MTLShader.cpp"), standard="gnu++20")


class RendererSelection(unittest.TestCase):
    def test_metal_is_explicit_only(self):
        compiler = shutil.which("c++")
        if not compiler:
            self.skipTest("no host C++ compiler")
        types = (EMU / "system_config_types.h").read_text()
        factory = (EMU / "RSX/Core/RSXRendererFactory.cpp").read_text()
        values, _ = brace_block(types, types.index("enum class video_renderer"))
        resolve, _ = brace_block(factory, factory.index("video_renderer resolve_render_backend_type("))

        for apple, vulkan, metal in itertools.product((False, True), repeat=3):
            with self.subTest(apple=apple, vulkan=vulkan, metal=metal):
                flags = ["-D" if enabled else "-U" for enabled in (apple, vulkan, metal)]
                names = ["__APPLE__", "HAVE_VULKAN", "HAVE_METAL"]
                source = f"enum class video_renderer {values};\nconstexpr video_renderer resolve(video_renderer renderer) {resolve}\n"
                expected = [0, (2 if vulkan else 0) if apple else 1, 2 if vulkan else 0, 3 if metal else 0]
                for index, name in enumerate(("null", "opengl", "vulkan", "metal")):
                    source += f"static_assert(int(video_renderer::{name}) == {index});\n"
                    source += f"static_assert(int(resolve(video_renderer::{name})) == {expected[index]});\n"
                args = [compiler, "-std=c++17", "-x", "c++", "-fsyntax-only", "-"]
                args += [flag + name for flag, name in zip(flags, names)]
                result = subprocess.run(args, input=source, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
