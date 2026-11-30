"""One Controllers-page entry per physical device, despite rotating BLE private addresses.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_bt import STALE_S, dedupe_devices, stale_private_entries  # noqa: E402

NOW = 10_000.0


def dev(mac, name="Xbox Wireless Controller", paired=False, connected=False, addr_type="random", seen=NOW - 5):
    return {"mac": mac, "name": name, "paired": paired, "trusted": paired, "connected": connected,
            "addr_type": addr_type, "last_seen": seen}


class Dedupe(unittest.TestCase):
    def test_private_address_copies_of_a_paired_controller_are_hidden(self):
        devs = [dev("AA:00:00:00:00:01", paired=True, connected=True, addr_type="public"),
                dev("5A:11:11:11:11:11"), dev("6B:22:22:22:22:22"), dev("7C:33:33:33:33:33")]
        out = dedupe_devices(devs, NOW)
        self.assertEqual([d["mac"] for d in out], ["AA:00:00:00:00:01"])

    def test_during_a_user_scan_one_unpaired_entry_per_name_shows(self):
        devs = [dev("AA:00:00:00:00:01", paired=True, addr_type="public"),
                dev("5A:11:11:11:11:11", seen=NOW - 50), dev("6B:22:22:22:22:22", seen=NOW - 2)]
        out = dedupe_devices(devs, NOW, user_scanning=True)
        self.assertEqual([d["mac"] for d in out], ["AA:00:00:00:00:01", "6B:22:22:22:22:22"])

    def test_stale_unpaired_entries_drop_out(self):
        devs = [dev("5A:11:11:11:11:11", name="Quest 3", seen=NOW - STALE_S - 1)]
        self.assertEqual(dedupe_devices(devs, NOW), [])

    def test_paired_devices_always_stay(self):
        devs = [dev("AA:00:00:00:00:01", name="DualSense", paired=True, addr_type="public", seen=0)]
        self.assertEqual(len(dedupe_devices(devs, NOW)), 1)

    def test_only_stale_unpaired_private_entries_are_forgotten(self):
        devs = [dev("AA:00:00:00:00:01", paired=True, seen=0),                    # paired: never
                dev("5A:11:11:11:11:11", seen=NOW - STALE_S - 1),               # stale private: yes
                dev("6B:22:22:22:22:22"),                                       # heard just now: no
                dev("7C:33:33:33:33:33", addr_type="public", seen=0)]           # public: no
        self.assertEqual(stale_private_entries(devs, NOW), ["5A:11:11:11:11:11"])


if __name__ == "__main__":
    unittest.main()
