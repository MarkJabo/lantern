"""Which Bluetooth adapter Lantern uses: never none while one works.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_bt import choose_adapter  # noqa: E402

BUS = {"/org/bluez/hci0": "uart", "/org/bluez/hci1": "usb"}.get


class ChooseAdapter(unittest.TestCase):
    def test_builtin_by_default(self):
        self.assertEqual(choose_adapter(["/org/bluez/hci0", "/org/bluez/hci1"], BUS, "builtin")[0], "/org/bluez/hci0")

    def test_usb_when_preferred_and_working(self):
        path, why = choose_adapter(["/org/bluez/hci0", "/org/bluez/hci1"], BUS, "usb")
        self.assertEqual((path, why), ("/org/bluez/hci1", "the USB adapter"))

    def test_falls_back_when_the_usb_adapter_fails(self):
        path, why = choose_adapter(["/org/bluez/hci0", "/org/bluez/hci1"], BUS, "usb", {"/org/bluez/hci1"})
        self.assertEqual(path, "/org/bluez/hci0")
        self.assertIn("wouldn't start", why)

    def test_falls_back_when_the_usb_adapter_is_unplugged(self):
        path, why = choose_adapter(["/org/bluez/hci0"], BUS, "usb")
        self.assertEqual(path, "/org/bluez/hci0")
        self.assertIn("isn't plugged in", why)

    def test_usb_only_is_still_used(self):
        self.assertEqual(choose_adapter(["/org/bluez/hci1"], BUS, "builtin")[0], "/org/bluez/hci1")

    def test_nothing_at_all(self):
        self.assertIsNone(choose_adapter([], BUS, "usb")[0])


if __name__ == "__main__":
    unittest.main()
