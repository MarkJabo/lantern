"""Bluetooth signal strength and adapter detection.

Run: python3 -m unittest discover tests
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_hci as hci  # noqa: E402


class StrengthTest(unittest.TestCase):
    def test_le_is_real_dbm(self):
        s = hci.strength(-63, hci.LE_LINK)
        self.assertEqual((s["dbm"], s["approx"], s["bars"], s["weak"]), (-63, False, 3, False))

    def test_classic_is_relative_to_golden_range(self):
        self.assertEqual(hci.strength(0, 1)["dbm"], -56)
        self.assertEqual(hci.strength(-10, 1)["dbm"], -66)
        self.assertTrue(hci.strength(-10, 1)["approx"])
        self.assertTrue(hci.strength(-30, 1)["weak"])
        self.assertEqual(hci.strength(4, 1)["dbm"], -32)

    def test_bars(self):
        self.assertEqual([hci.bars(d) for d in (-45, -65, -75, -85, -95)], [4, 3, 2, 1, 0])
        self.assertIsNone(hci.strength(None, 1))


@unittest.skipUnless(os.name == "posix", "symlinked sysfs fixture")
class AdaptersTest(unittest.TestCase):
    def test_builtin_and_usb(self):
        with tempfile.TemporaryDirectory() as root:
            r = Path(root)
            uart = r / "devices/platform/soc/serial0/serial0-0/bluetooth/hci0"
            usbdev = r / "devices/platform/xhci/usb1/1-1"
            usbif = usbdev / "1-1:1.0"
            for d in (uart, usbif / "bluetooth/hci1", r / "class/bluetooth"):
                d.mkdir(parents=True)
            (usbdev / "idVendor").write_text("2357\n")
            (usbdev / "idProduct").write_text("0604\n")
            (usbdev / "product").write_text("USB Adapter\n")
            (uart / "device").symlink_to(uart.parent.parent)
            hci1 = usbif / "bluetooth/hci1"
            (hci1 / "device").symlink_to(usbif)
            (r / "class/bluetooth/hci0").symlink_to(uart)
            (r / "class/bluetooth/hci1").symlink_to(hci1)
            (r / "class/bluetooth/hci0:11").symlink_to(uart)  # a connection, not an adapter
            ads = hci.adapters(root)
            self.assertEqual([a["name"] for a in ads], ["hci0", "hci1"])
            self.assertEqual(ads[0]["bus"], "uart")
            self.assertEqual(ads[1]["bus"], "usb")
            self.assertEqual(ads[1]["usb"]["product"], "USB Adapter")


if __name__ == "__main__":
    unittest.main()
