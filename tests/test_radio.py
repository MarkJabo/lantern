"""Radio interference checks, against a fake /sys tree.

Run: python3 -m unittest discover tests
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_radio as radio  # noqa: E402


def write(root, rel, text):
    p = Path(root, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def usb_port(root, bus, port, usb3_peer):
    d = Path(root, f"bus/usb/devices/usb{bus}/{bus}-0:1.0/usb{bus}-port{port}")
    d.mkdir(parents=True, exist_ok=True)
    if usb3_peer:
        (d / "peer").mkdir()


def usb_dev(root, name, speed, product, klass="00"):
    write(root, f"bus/usb/devices/{name}/speed", speed)
    write(root, f"bus/usb/devices/{name}/product", product)
    write(root, f"bus/usb/devices/{name}/bDeviceClass", klass)


@unittest.skipUnless(os.name == "posix", "sysfs paths contain colons")
class Receivers(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        usb_port(self.root, 1, 1, usb3_peer=True)   # blue port
        usb_port(self.root, 3, 2, usb3_peer=False)  # black port

    def test_receiver_in_blue_port(self):
        usb_dev(self.root, "1-1", "12", "USB Receiver")
        self.assertEqual(radio.receivers_in_usb3_ports(self.root), ["USB Receiver"])

    def test_receiver_in_black_port_is_fine(self):
        usb_dev(self.root, "3-2", "12", "USB Receiver")
        self.assertEqual(radio.receivers_in_usb3_ports(self.root), [])

    def test_fast_devices_and_hubs_are_not_receivers(self):
        usb_dev(self.root, "1-1", "480", "Flash drive")
        self.assertEqual(radio.receivers_in_usb3_ports(self.root), [])
        usb_dev(self.root, "1-1", "12", "Hub", klass="09")
        self.assertEqual(radio.receivers_in_usb3_ports(self.root), [])

    def test_behind_a_hub_in_a_blue_port(self):
        usb_dev(self.root, "1-1.3", "1.5", "Dongle")
        self.assertEqual(radio.receivers_in_usb3_ports(self.root), ["Dongle"])


class Network(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        write(self.root, "class/net/eth0/device/x", "")
        write(self.root, "class/net/eth0/carrier", "1")
        write(self.root, "class/net/wlan0/device/x", "")
        write(self.root, "class/net/wlan0/wireless/x", "")
        write(self.root, "class/net/wlan0/carrier", "1")
        write(self.root, "class/net/wlan0/operstate", "up")
        write(self.root, "class/net/lo/carrier", "1")

    def test_ethernet(self):
        self.assertTrue(radio.ethernet_up(self.root))
        write(self.root, "class/net/eth0/carrier", "0")
        self.assertFalse(radio.ethernet_up(self.root))  # wlan0 and lo don't count

    def test_wifi_warning_offers_turning_off_only_with_a_cable(self):
        with mock.patch.object(radio, "wifi_enabled", return_value=True):
            w = radio.warnings(self.root)
            self.assertEqual(w[0].get("action"), "wifi_off")
            write(self.root, "class/net/eth0/carrier", "0")
            w = radio.warnings(self.root)
            self.assertNotIn("action", w[0])

    def test_no_warnings_when_wifi_off(self):
        with mock.patch.object(radio, "wifi_enabled", return_value=False):
            self.assertEqual(radio.warnings(self.root), [])
            self.assertIsNone(radio.pairing_hint(self.root))


if __name__ == "__main__":
    unittest.main()
