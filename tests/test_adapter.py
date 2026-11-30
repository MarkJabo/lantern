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


class Rfkill(unittest.TestCase):
    """systemd-rfkill restores a saved block on every plug-in: Lantern clears
    the soft block of the adapter it's about to power on, never a hard one."""

    def rig(self, soft, hard, index=3):
        import tempfile
        root = Path(tempfile.mkdtemp())
        sw = root / "class/bluetooth/hci1/rfkill3"
        sw.mkdir(parents=True)
        for f, v in (("index", index), ("soft", soft), ("hard", hard)):
            (sw / f).write_text(f"{v}\n")
        dev = root / "rfkill"
        dev.write_bytes(b"")
        return root, dev

    def test_soft_block_is_cleared(self):
        import lantern_hci
        root, dev = self.rig(1, 0)
        self.assertEqual(lantern_hci.unblock("hci1", str(root), str(dev)), "unblocked")
        # struct rfkill_event: idx 3, type all, op change, soft 0, hard 0
        self.assertEqual(dev.read_bytes(), bytes([3, 0, 0, 0, 0, 2, 0, 0]))

    def test_not_blocked_writes_nothing(self):
        import lantern_hci
        root, dev = self.rig(0, 0)
        self.assertEqual(lantern_hci.unblock("hci1", str(root), str(dev)), "not blocked")
        self.assertEqual(dev.read_bytes(), b"")

    def test_hard_block_is_left_alone(self):
        import lantern_hci
        root, dev = self.rig(1, 1)
        self.assertEqual(lantern_hci.unblock("hci1", str(root), str(dev)), "hard blocked")
        self.assertEqual(dev.read_bytes(), b"")

    def test_adapter_without_a_switch(self):
        import lantern_hci
        self.assertEqual(lantern_hci.unblock("hci9", "/nonexistent"), "not blocked")


if __name__ == "__main__":
    unittest.main()
