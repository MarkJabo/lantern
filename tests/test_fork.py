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

    def conf(self, games, binary=None):
        (Path(self.d) / "moonlight-fork.json").write_text(
            json.dumps({"binary": str(binary or self.bin), "games": games}))

    def pick(self, app):
        return lantern_fork.stream_binary(self.d, app, "moonlight-qt")

    def test_no_file_is_stock(self):
        self.assertEqual(self.pick("Any"), "moonlight-qt")

    def test_listed_game_uses_fork(self):
        self.conf(["Spider-Man"])
        self.assertEqual(self.pick("Spider-Man"), str(self.bin))
        self.assertEqual(self.pick("Other"), "moonlight-qt")

    def test_star_means_every_game(self):
        self.conf(["*"])
        self.assertEqual(self.pick("Other"), str(self.bin))

    def test_missing_binary_is_stock(self):
        self.conf(["*"], binary=Path(self.d) / "gone")
        self.assertEqual(self.pick("Other"), "moonlight-qt")

    def test_broken_file_is_stock(self):
        (Path(self.d) / "moonlight-fork.json").write_text("{not json")
        self.assertEqual(self.pick("Other"), "moonlight-qt")
        (Path(self.d) / "moonlight-fork.json").write_text("[1, 2]")
        self.assertEqual(self.pick("Other"), "moonlight-qt")


if __name__ == "__main__":
    unittest.main()
