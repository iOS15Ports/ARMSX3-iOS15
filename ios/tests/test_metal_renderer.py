import itertools
import shutil
import subprocess
import unittest
from pathlib import Path

from source_helpers import brace_block


EMU = Path(__file__).resolve().parents[2] / "rpcs3" / "Emu"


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
