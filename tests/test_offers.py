"""Which Bluetooth devices Lantern may offer ("wants to connect") or auto-pair.

Run: python3 -m unittest discover tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from lantern_bt import note_seen, offer_candidate, offer_payload  # noqa: E402

GAMEPAD_CLASS = 0x002508      # Peripheral, gamepad (what a DualSense reports)
MAC = "AA:BB:CC:00:11:22"     # placeholder


def dualsense(**props):
    d = {"Address": MAC, "Name": "DualSense Wireless Controller", "Class": GAMEPAD_CLASS,
         "Icon": "input-gaming", "Paired": False, "Bonded": False, "Trusted": False, "Connected": False}
    d.update(props)
    return d


def heard(times, mac=MAC):
    seen = {}
    for t in times:
        note_seen(seen, mac, t)
    return seen


class OfferCandidate(unittest.TestCase):
    NOW = 1000.0

    def steady(self):
        # What BlueZ really reports for a controller in pairing mode over classic
        # Bluetooth: one sighting per inquiry cycle (~10 s apart), or once per scan.
        return heard([self.NOW - 10, self.NOW])

    def test_new_gamepad_in_pairing_mode_is_offered(self):
        self.assertTrue(offer_candidate(dualsense(), self.steady(), self.NOW, {}))

    def test_already_paired_is_never_offered(self):
        for prop in ("Paired", "Bonded", "Trusted", "Connected"):
            with self.subTest(prop=prop):
                self.assertFalse(offer_candidate(dualsense(**{prop: True}), self.steady(), self.NOW, {}))

    def test_recently_paired_controller_reconnecting_is_ignored(self):
        # It was paired (normal way) a few minutes ago; BlueZ briefly sees it
        # as an unpaired, discoverable device while it reconnects.
        recently = {MAC: self.NOW - 120}
        self.assertFalse(offer_candidate(dualsense(), self.steady(), self.NOW, recently))
        # ...but long after, it's a genuinely new request again.
        self.assertTrue(offer_candidate(dualsense(), self.steady(), self.NOW, {MAC: self.NOW - 3600}))

    def test_brief_blip_is_not_pairing_mode(self):
        self.assertFalse(offer_candidate(dualsense(), heard([self.NOW]), self.NOW, {}))
        self.assertFalse(offer_candidate(dualsense(), heard([self.NOW - 0.5, self.NOW]), self.NOW, {}))

    def test_seen_in_consecutive_background_scans(self):
        # 8 s scans every 24 s: one sighting per scan must still add up.
        self.assertTrue(offer_candidate(dualsense(), heard([self.NOW - 24, self.NOW]), self.NOW, {}))

    def test_stale_sighting_is_not_pairing_mode(self):
        old = heard([self.NOW - 120, self.NOW - 100])
        self.assertFalse(offer_candidate(dualsense(), old, self.NOW, {}))
        # Two sightings too far apart don't add up either.
        self.assertFalse(offer_candidate(dualsense(), heard([self.NOW - 60, self.NOW]), self.NOW, {}))

    def test_non_gamepads_are_never_offered(self):
        phone = {"Address": MAC, "Name": "Wireless Controller Phone", "Class": 0x5a020c, "Icon": "phone"}
        self.assertFalse(offer_candidate(phone, self.steady(), self.NOW, {}))
        # Name alone doesn't count, only what the device declares.
        named = {"Address": MAC, "Name": "Xbox Wireless Controller", "Icon": "audio-headset"}
        self.assertFalse(offer_candidate(named, self.steady(), self.NOW, {}))

    def test_ble_gamepad_by_appearance(self):
        xbox = {"Address": MAC, "Name": "Xbox Wireless Controller", "Appearance": 0x03C4}
        self.assertTrue(offer_candidate(xbox, self.steady(), self.NOW, {}))


class OfferPayload(unittest.TestCase):
    def test_shortcut_button_only_with_a_controller_connected(self):
        self.assertEqual(offer_payload(MAC, "DualSense", True)["press"], "select")
        # Only a keyboard / TV remote: no controller button to name ("choose Pair").
        self.assertIsNone(offer_payload(MAC, "DualSense", False)["press"])


if __name__ == "__main__":
    unittest.main()
