"""Reading controller events without python-evdev's leaking reader (fixed there in 1.9.3).

Run: python3 -m unittest discover tests
"""

import os
import re
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

LIB = Path(__file__).resolve().parent.parent / "lib"
sys.path.insert(0, str(LIB))

import lantern_input as li  # noqa: E402
from lantern_library import Library  # noqa: E402


@unittest.skipIf(struct.calcsize("l") != 8, "the kernel's event format needs a 64-bit Linux long")
class ReadEvents(unittest.TestCase):
    def setUp(self):
        r, self.w = os.pipe()
        os.set_blocking(r, False)
        self.dev = SimpleNamespace(fd=r)
        self.addCleanup(os.close, r)

    def test_reads_the_kernels_format(self):
        os.write(self.w, struct.pack("llHHi", 1700000000, 250000, 1, 304, 1) + struct.pack("llHHi", 1700000000, 250000, 0, 0, 0))
        a, b = li.read_events(self.dev)
        self.assertEqual((a.type, a.code, a.value, a.timestamp()), (1, 304, 1, 1700000000.25))
        self.assertEqual((b.type, b.code), (0, 0))
        os.close(self.w)

    def test_nothing_waiting(self):
        with self.assertRaises(BlockingIOError):
            li.read_events(self.dev)
        os.close(self.w)


class NoLeakyReader(unittest.TestCase):
    def test_the_library_reader_isnt_used(self):
        for f in LIB.glob("*.py"):
            src = re.sub(r"#.*", "", f.read_text(encoding="utf-8"))
            self.assertIsNone(re.search(r"dev\.read(_one|_loop)?\(", src), f"{f.name} uses InputDevice.read()")


class OldData(unittest.TestCase):
    def test_a_removed_features_keys_go_and_the_rest_stays(self):
        lib = Library(Path(tempfile.mkdtemp()) / "library.json")
        lib.record_play("pc", "Hades", now=5)
        lib.set_favorite("pc", "Hades", True)
        data = lib._read()
        data["pc"]["Hades"].update(auto_fps=60, perf=[{"fps": 98}])
        lib._write(data)
        self.assertTrue(lib.forget_keys(("auto_fps", "perf")))
        self.assertEqual(lib.for_host("pc")["Hades"], {"plays": 1, "last": 5.0, "fav": True})
        self.assertFalse(lib.forget_keys(("auto_fps", "perf")))


if __name__ == "__main__":
    unittest.main()
