"""Play history and favorites.

Run: python3 -m unittest discover tests
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_library import Library  # noqa: E402


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.lib = Library(Path(tempfile.mkdtemp()) / "library.json")

    def test_plays_count_up_and_remember_when(self):
        self.lib.record_play("pc", "Hades", now=100)
        e = self.lib.record_play("pc", "Hades", now=200)
        self.assertEqual(e, {"plays": 2, "last": 200.0})
        self.assertEqual(self.lib.for_host("other"), {})

    def test_favorites_toggle_and_survive_plays(self):
        self.lib.set_favorite("pc", "Balatro", True)
        self.lib.record_play("pc", "Balatro", now=5)
        self.assertEqual(self.lib.for_host("pc")["Balatro"], {"fav": True, "plays": 1, "last": 5.0})
        self.lib.set_favorite("pc", "Balatro", False)
        self.assertNotIn("fav", self.lib.for_host("pc")["Balatro"])

    def test_unfavoriting_an_unplayed_game_leaves_no_entry(self):
        self.lib.set_favorite("pc", "Celeste", True)
        self.lib.set_favorite("pc", "Celeste", False)
        self.assertNotIn("Celeste", self.lib.for_host("pc"))

    def test_a_broken_file_starts_fresh(self):
        self.lib.path.write_text("{not json")
        self.assertEqual(self.lib.for_host("pc"), {})
        self.lib.record_play("pc", "Hades", now=1)
        self.assertEqual(self.lib.for_host("pc")["Hades"]["plays"], 1)

    def test_recently_added(self):
        # The first list is the baseline; games that show up later get a time.
        self.lib.record_play("pc", "Hades", now=50)  # history from before this feature
        h = self.lib.note_apps("pc", ["Hades", "Balatro"], now=100)
        self.assertEqual((h["Hades"]["added"], h["Balatro"]["added"]), (0.0, 0.0))
        self.assertEqual(h["Hades"]["plays"], 1)
        h = self.lib.note_apps("pc", ["Hades", "Balatro", "Outer Wilds"], now=200)
        self.assertEqual(h["Outer Wilds"]["added"], 200.0)
        self.assertEqual(h["Balatro"]["added"], 0.0)


if __name__ == "__main__":
    unittest.main()
