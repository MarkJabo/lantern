"""Button names follow the controller: PlayStation names for Sony pads, Xbox
names for everything else, never a mix.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_input import InputBridge, choose_family, family_from_names  # noqa: E402

# The UI's label table, mirrored here so a change to one shows up in review.
LABELS = {
    "xbox": {"a": "A", "b": "B", "y": "Y", "start": "Menu", "select": "View", "lb": "LB", "rb": "RB"},
    "ps": {"a": "Cross", "b": "Circle", "y": "Triangle", "start": "Options", "select": "Create", "lb": "L1", "rb": "R1"},
}


class FamilyFromNames(unittest.TestCase):
    def test_sony_pads(self):
        self.assertEqual(family_from_names(["DualSense Wireless Controller"]), "ps")
        self.assertEqual(family_from_names(["DualShock 4"]), "ps")
        self.assertEqual(family_from_names(["Wireless Controller"]), "ps")  # how a DS4 names itself

    def test_everything_else(self):
        self.assertEqual(family_from_names(["Xbox Wireless Controller"]), "xbox")
        self.assertEqual(family_from_names(["Pro Controller", "8BitDo SN30 Pro"]), "xbox")
        self.assertIsNone(family_from_names([]))


class ChooseFamily(unittest.TestCase):
    def test_connected_controller_wins(self):
        self.assertEqual(choose_family(["ps"], None, None, None), "ps")
        self.assertEqual(choose_family(["xbox", "ps"], "ps", None, None), "ps")  # the one last pressed
        self.assertEqual(choose_family(["xbox"], "ps", None, None), "xbox")      # last-used one is gone

    def test_dualsense_owner_with_only_a_keyboard_connected(self):
        # The "wants to connect" bug: DualSense unpaired, only the USB remote
        # connected. Must not fall back to Xbox names.
        self.assertEqual(choose_family([], None, "ps", None), "ps")
        self.assertEqual(choose_family([], None, None, "ps"), "ps")

    def test_default_is_xbox(self):
        self.assertEqual(choose_family([], None, None, None), "xbox")


class FakeDevice:
    def __init__(self, kind, family="xbox", name="Pad"):
        self.kind, self.family, self.name = kind, family, name
        self.uniq, self.bluetooth = "", True
        self.last_event = 0.0
        self.live = True

    def battery(self):
        return None


class BridgeStatus(unittest.TestCase):
    def bridge(self, devices, hint=None):
        b = InputBridge(hub=None, mock=True)
        b.devices = {f"/dev/input/event{i}": d for i, d in enumerate(devices)}
        b.family_hint = (lambda: hint) if hint else None
        return b

    def test_offer_card_label_for_a_dualsense_household(self):
        b = self.bridge([FakeDevice("keyboard", name="USB remote")], hint="ps")
        family = b.status()["family"]
        self.assertEqual(LABELS[family]["select"], "Create")
        self.assertNotEqual(LABELS[family]["select"], "View")

    def test_never_mixes_families(self):
        b = self.bridge([FakeDevice("pad", "ps", "DualSense Wireless Controller")])
        st = b.status()
        labels = LABELS[st["family"]]
        self.assertEqual((labels["a"], labels["start"], labels["select"], labels["lb"]),
                         ("Cross", "Options", "Create", "L1"))
        xbox_only = set(LABELS["xbox"].values()) - set(LABELS["ps"].values())
        self.assertFalse(xbox_only & set(labels.values()))

    def test_remembers_family_after_the_controller_leaves(self):
        b = self.bridge([])
        b.remembered_family = "ps"
        self.assertEqual(b.status()["family"], "ps")


if __name__ == "__main__":
    unittest.main()
