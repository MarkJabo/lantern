"""Controller start-up: discovery stays off, and driver restarts back off.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_bt import HEAL_BACKOFF, SETTLE_S, controllers_settling, heal_wait  # noqa: E402


class Settling(unittest.TestCase):
    def test_just_connected_holds_discovery_off(self):
        self.assertTrue(controllers_settling([(100.0, True)], 100.0 + SETTLE_S - 1))

    def test_working_controller_after_settling(self):
        self.assertFalse(controllers_settling([(100.0, True)], 100.0 + SETTLE_S + 1))

    def test_connected_without_gamepad_device(self):
        self.assertTrue(controllers_settling([(0.0, False)], 10_000.0))

    def test_nothing_connected(self):
        self.assertFalse(controllers_settling([], 10_000.0))


class Backoff(unittest.TestCase):
    def test_first_restart_is_immediate_then_grows(self):
        waits = [heal_wait(n) for n in range(len(HEAL_BACKOFF) + 1)]
        self.assertEqual(waits[0], 0)
        self.assertEqual(waits[1:], list(HEAL_BACKOFF))
        self.assertEqual(waits[1:], sorted(waits[1:]))

    def test_gives_up(self):
        self.assertIsNone(heal_wait(len(HEAL_BACKOFF) + 1))
        self.assertIsNone(heal_wait(99))


if __name__ == "__main__":
    unittest.main()
