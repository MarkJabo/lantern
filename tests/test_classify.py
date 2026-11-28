"""Which input devices the bridge watches, and as what. Needs python3-evdev (runs on the Pi).

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_input  # noqa: E402

E = lantern_input.E


class Dev:
    def __init__(self, name, keys, bus=0x05, phys="aa:bb/input0"):
        self.name, self.phys, self.uniq = name, phys, ""
        self.info = SimpleNamespace(bustype=bus, vendor=0, product=0)
        self._keys = keys

    def capabilities(self):
        return {E.EV_KEY: self._keys}


@unittest.skipIf(E is None, "python3-evdev not installed")
class ClassifyTest(unittest.TestCase):
    def setUp(self):
        self.b = lantern_input.InputBridge(hub=None)
        self.b.available = True
        self.b.vol_keys = {E.KEY_VOLUMEUP: "up", E.KEY_VOLUMEDOWN: "down", E.KEY_MUTE: "mute"}
        self.letters = [getattr(E, f"KEY_{c}") for c in "QWERTYUIOPASDFGHJKLZXCVBNM"]

    def kind(self, *a, **kw):
        return self.b._classify(Dev(*a, **kw))

    def test_every_kind(self):
        vol = [E.KEY_VOLUMEUP, E.KEY_VOLUMEDOWN, E.KEY_MUTE]
        self.assertEqual(self.kind("DualSense Wireless Controller", [E.BTN_SOUTH, E.BTN_EAST]), "pad")
        self.assertIsNone(self.kind("DualSense Wireless Controller Touchpad", [E.BTN_LEFT]))
        self.assertIsNone(self.kind("DualSense Wireless Controller Motion Sensors", []))
        self.assertIsNone(self.kind("Some Wireless Mouse", vol + [E.BTN_LEFT]))
        self.assertEqual(self.kind("Keyboard", self.letters + vol), "keyboard")
        self.assertEqual(self.kind("Keyboard Consumer Control", vol + [E.KEY_PLAYPAUSE]), "media")
        self.assertIsNone(self.kind("Xbox Wireless Controller Consumer Control", [E.KEY_RECORD]))
        self.assertEqual(self.kind("vc4-hdmi-0", vol + [E.KEY_OK], bus=lantern_input.BUS_CEC), "remote")
        self.assertIsNone(self.kind("Keyboard", self.letters, phys=lantern_input.UINPUT_PHYS))


if __name__ == "__main__":
    unittest.main()
