"""Background Bluetooth discovery shares the radio with connected controllers,
so it must never run during a game and stay rare while a controller is in use.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_bt import scan_schedule  # noqa: E402


def sched(screen="launcher", asleep=False, paired=True, pads=0, someone=False, watching=False):
    return scan_schedule(screen, asleep, paired, pads, someone, watching)


class ScanSchedule(unittest.TestCase):
    def test_never_during_a_stream(self):
        for pads in (0, 1, 2):
            for watching in (False, True):
                with self.subTest(pads=pads, watching=watching):
                    self.assertEqual(sched("stream", pads=pads, someone=pads > 0, watching=watching)[0], False)
        self.assertFalse(sched("moonlight")[0])  # classic Moonlight UI / streaming from it
        self.assertFalse(sched("off")[0])        # desktop or terminal

    def test_no_background_scans_while_a_controller_is_in_use(self):
        allowed, mode, duty = sched(pads=1, someone=True)
        self.assertTrue(allowed)   # a Scan the user starts on the Controllers page still runs
        self.assertEqual(mode, "offer")
        self.assertIsNone(duty)    # but nothing in the background

    def test_not_even_on_the_controllers_page(self):
        # The page shows dropouts; its own scanning mustn't cause them.
        self.assertEqual(sched(pads=1, someone=True, watching=True), (True, "offer", None))

    def test_often_when_no_controller_is_connected(self):
        self.assertEqual(sched(pads=0, someone=False), (True, "auto", (10, 25)))
        # A keyboard or TV remote is connected, but no controller: offer, don't auto-pair.
        self.assertEqual(sched(pads=0, someone=True), (True, "offer", (8, 24)))

    def test_asleep(self):
        self.assertFalse(sched(asleep=True, paired=True)[0])
        # Never paired a controller at all: keep listening so one can wake/set up Lantern.
        self.assertTrue(sched(asleep=True, paired=False)[0])


if __name__ == "__main__":
    unittest.main()
