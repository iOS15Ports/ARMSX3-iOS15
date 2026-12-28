"""Exercise the PPU yield detector with synthetic syscall indices and host times."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]

DRIVER = r'''
#include "Emu/Cell/PPUYieldPark.h"
#include <cassert>

int main()
{
	ppu_yield_park detector;
	for (unsigned index = 0; index < 15; ++index)
	{
		assert(!detector.should_park(4, 8, index, 1000 + index));
	}

	const auto almost = detector;
	assert(detector.should_park(4, 8, 15, 1100));
	assert(!detector.should_park(4, 8, 16, 1101));
	assert(!ppu_yield_park(almost).should_park(4, 8, 15, 1101));
	assert(!ppu_yield_park(almost).should_park(4, 8, 15, 999));
	assert(!ppu_yield_park(almost).should_park(12, 8, 15, 1015));
	assert(!ppu_yield_park(almost).should_park(4, 12, 15, 1015));

	detector = almost;
	for (unsigned index = 16; index < 31; ++index)
	{
		assert(!detector.should_park(4, 8, index, 1016));
	}
	assert(detector.should_park(4, 8, 31, 1016));
}
'''


class PpuYieldParkTest(unittest.TestCase):
    def test_bursts_and_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "test_ppu_yield_park"
            subprocess.run([os.environ.get("CXX", "c++"), "-std=c++20", "-I", str(ROOT / "rpcs3"),
                            "-x", "c++", "-", "-o", str(binary)], input=DRIVER, text=True, check=True, timeout=60)
            subprocess.run([str(binary)], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
