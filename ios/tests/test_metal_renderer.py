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

void test_cache()
{
	surface_cache<int> cache;
	const auto half = cache.byte_limit / 2;
	assert(!cache.insert(first, 1, 0) && !cache.insert(first, 1, cache.byte_limit + 1));
	assert(cache.insert(first, 1, half) && cache.insert(second, 2, half));
	assert(*cache.find(first) == 1);
	assert(cache.insert(zeta, 3, half));
	assert(!cache.find(second) && cache.find(first) && cache.find(zeta));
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
	key.blend_state = 1;
	pipelines[key]++;
	key.depth_stencil_state = 1;
	pipelines[key]++;
	assert(pipelines.size() == 7);
}
"""


class MetalLogic(unittest.TestCase):
    def run_driver(self, source):
        compiler = shutil.which("c++")
        if not compiler:
            self.skipTest("no host C++ compiler")
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "metal_logic"
            args = [compiler, "-std=c++20", "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(EMU / "RSX/MTL"),
                    "-isystem", str(EMU.parent), "-isystem", str(EMU.parents[1]), "-x", "c++", "-", "-o", str(binary)]
            built = subprocess.run(args, input=source, capture_output=True, text=True, timeout=60)
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_guest_layout_and_bgra_upload(self):
        self.run_driver(SCANOUT_DRIVER)

    def test_surface_binding_cache_and_clear_masks(self):
        self.run_driver(SURFACE_DRIVER)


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
