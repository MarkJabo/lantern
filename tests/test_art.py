"""Game art: name matching and the host's placeholder images.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_art import NOT_GAMES, image_ext, is_placeholder, norm  # noqa: E402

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


class Placeholders(unittest.TestCase):
    def test_tiny_images_are_placeholders(self):
        self.assertTrue(is_placeholder(PNG + b"\0" * 600))  # like the host's 680-byte box.png

    def test_real_cover(self):
        self.assertFalse(is_placeholder(PNG + bytes(range(256)) * 200))

    def test_same_image_for_several_apps_is_a_placeholder(self):
        seen = {}
        img = PNG + b"\x01" * 9000
        self.assertFalse(is_placeholder(img, seen))
        self.assertTrue(is_placeholder(img, seen))

    def test_formats(self):
        self.assertEqual(image_ext(b"\xff\xd8\xff\xe0rest"), "jpg")
        self.assertEqual(image_ext(PNG + b"rest"), "png")
        self.assertIsNone(image_ext(b"<html>not an image"))


if __name__ == "__main__":
    unittest.main()
