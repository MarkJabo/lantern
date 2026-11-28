"""Game art: name matching and the host's placeholder images.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_art import NOT_GAMES, best_match, image_ext, is_placeholder, norm  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n"


class Names(unittest.TestCase):
    def test_norm(self):
        self.assertEqual(norm("Hades II™"), "hades ii")
        self.assertEqual(norm("Hollow Knight: Silksong"), "hollow knight silksong")
        self.assertEqual(norm("  The Legend of Zelda®  Tears  of the Kingdom "), "the legend of zelda tears of the kingdom")

    def test_never_look_up_non_games(self):
        for name in ("Desktop", "Steam", "Steam Big Picture", "Remote Input", "Remote Monitor"):
            self.assertTrue(NOT_GAMES.match(name), name)
        for name in ("Elden Ring", "Balatro", "Steamworld Dig"):
            self.assertFalse(NOT_GAMES.match(name), name)


class Matching(unittest.TestCase):
    def test_exact_wins(self):
        self.assertEqual(best_match("Hades II", ["Hades", "Hades II", "Hades II: Soundtrack"]), 1)

    def test_subtitle_or_main_title(self):
        self.assertEqual(best_match("Tears of the Kingdom", ["The Legend of Zelda: Tears of the Kingdom"]), 0)
        self.assertEqual(best_match("Avatar", ["Avatar: Frontiers of Pandora", "Avatar - The Last Airbender"]), 0)

    def test_no_loose_matches(self):
        self.assertIsNone(best_match("Ocarina", ["The Legend of Zelda: Ocarina of Time"]))
        self.assertIsNone(best_match("Hades", ["Hades II"]))
        self.assertIsNone(best_match("", ["Anything"]))


class Placeholders(unittest.TestCase):
    def test_tiny_images_are_placeholders(self):
        self.assertTrue(is_placeholder(PNG + b"\0" * 600))  # like the host's 680-byte box.png

    def test_real_cover(self):
        self.assertFalse(is_placeholder(PNG + bytes(range(256)) * 200))

    def test_same_image_for_several_apps_is_a_placeholder(self):
        seen = {}
        img = PNG + b"\x01" * 9000
        self.assertFalse(is_placeholder(img, seen, "Game A"))
        self.assertTrue(is_placeholder(img, seen, "Game B"))

    def test_same_app_again_after_a_refresh_keeps_its_cover(self):
        seen = {}
        img = PNG + b"\x02" * 9000
        self.assertFalse(is_placeholder(img, seen, "Ocarina of Time"))
        self.assertFalse(is_placeholder(img, seen, "Ocarina of Time"))

    def test_formats(self):
        self.assertEqual(image_ext(b"\xff\xd8\xff\xe0rest"), "jpg")
        self.assertEqual(image_ext(PNG + b"rest"), "png")
        self.assertIsNone(image_ext(b"<html>not an image"))


if __name__ == "__main__":
    unittest.main()
