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
static_assert(padded.bytes == 20 && padded.pitch == 12);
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
static_assert(!validate(buffer{0, 0, 4096, 4096}, format::xrgb, 0x10000000).bytes);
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


class Scanout(unittest.TestCase):
    def test_guest_layout_and_bgra_upload(self):
        compiler = shutil.which("c++")
        if not compiler:
            self.skipTest("no host C++ compiler")
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "scanout"
            args = [compiler, "-std=c++20", "-Wall", "-Wextra", "-Werror", "-I", str(EMU / "RSX/MTL"),
                    "-x", "c++", "-", "-o", str(binary)]
            built = subprocess.run(args, input=SCANOUT_DRIVER, capture_output=True, text=True, timeout=60)
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(ran.returncode, 0, ran.stderr)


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
