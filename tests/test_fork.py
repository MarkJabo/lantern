import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import lantern_fork  # noqa: E402


class StreamBinary(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.bin = Path(self.d) / "moonlight"
        self.bin.write_text("#!/bin/sh\n")
        os.chmod(self.bin, 0o755)

    def conf(self, binary=None):
        (Path(self.d) / "moonlight-fork.json").write_text(json.dumps({"binary": str(binary or self.bin)}))

    def pick(self, settings):
        return lantern_fork.stream_binary(self.d, settings, "moonlight-qt")

    def test_default_is_stock(self):
        self.conf()
        self.assertEqual(self.pick({}), "moonlight-qt")
        self.assertEqual(self.pick({"moonlight_build": "standard"}), "moonlight-qt")

    def test_haptics_uses_fork(self):
        self.conf()
        self.assertEqual(self.pick({"moonlight_build": "haptics"}), str(self.bin))

    def test_no_file_is_stock(self):
        self.assertEqual(self.pick({"moonlight_build": "haptics"}), "moonlight-qt")
        self.assertIsNone(lantern_fork.binary(self.d))

    def test_missing_binary_is_stock(self):
        self.conf(binary=Path(self.d) / "gone")
        self.assertEqual(self.pick({"moonlight_build": "haptics"}), "moonlight-qt")

    def test_broken_file_is_stock(self):
        for text in ("{not json", "[1, 2]"):
            (Path(self.d) / "moonlight-fork.json").write_text(text)
            self.assertEqual(self.pick({"moonlight_build": "haptics"}), "moonlight-qt")

    def test_clean_only_with_fork(self):
        self.assertEqual(lantern_fork.clean(self.d, "haptics"), (False, "haptics"))
        self.conf()
        self.assertEqual(lantern_fork.clean(self.d, "haptics"), (True, "haptics"))
        self.assertFalse(lantern_fork.clean(self.d, "rm -rf")[0])


if __name__ == "__main__":
    unittest.main()
