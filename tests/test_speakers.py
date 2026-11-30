"""Speaker test: what the TV accepts (HDMI ELD) and the per-speaker tones.

Run: python3 -m unittest discover tests
"""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import lantern_speakers as ls  # noqa: E402

# A TV that takes stereo PCM plus 5.1 Dolby Digital and DTS (as compressed audio).
ELD_STEREO_TV = """monitor_name\t\tSome TV
eld_valid\t\t1
speakers\t\t[0x1] FL/FR
sad_count\t\t2
sad0_coding_type\t[0x2] AC-3
sad0_channels\t\t6
sad0_rates\t\t[0xe0] 32000 44100 48000
sad1_coding_type\t[0x7] DTS
sad1_channels\t\t6
"""
ELD_RECEIVER = """monitor_name\t\tAVR
eld_valid\t\t1
sad_count\t\t2
sad0_coding_type\t[0x1] LPCM
sad0_channels\t\t8
sad1_coding_type\t[0xa] E-AC-3/DD+ (Dolby Digital Plus)
sad1_channels\t\t8
"""


class ELD(unittest.TestCase):
    def test_stereo_tv(self):
        info = ls.parse_eld(ELD_STEREO_TV)
        self.assertEqual(info["pcm_channels"], 2)
        self.assertEqual(info["formats"], [("Dolby Digital", 6), ("DTS", 6)])
        self.assertEqual(info["name"], "Some TV")

    def test_receiver_with_8_channel_pcm(self):
        info = ls.parse_eld(ELD_RECEIVER)
        self.assertEqual(info["pcm_channels"], 8)
        self.assertEqual(info["formats"], [("Dolby Digital Plus", 8)])

    def test_nothing_connected(self):
        self.assertIsNone(ls.parse_eld("monitor_name\t\t\neld_valid\t\t0\n"))
        self.assertIsNone(ls.parse_eld("monitor_name\t\t\nspeakers\t\t[0x0]\nsad_count\t\t0\n"))

    def test_driver_without_an_eld_valid_line(self):
        # The Pi's vc4 HDMI driver prints no eld_valid line.
        text = ELD_STEREO_TV.replace("eld_valid\t\t1\n", "")
        self.assertEqual(ls.parse_eld(text)["formats"], [("Dolby Digital", 6), ("DTS", 6)])


class Tone(unittest.TestCase):
    def test_only_the_chosen_channel_sounds(self):
        wav = ls.tone("5.1", "FC", seconds=0.2)
        self.assertEqual(wav[:4], b"RIFF")
        channels, rate = struct.unpack_from("<HI", wav, 22)
        self.assertEqual((channels, rate), (6, ls.RATE))
        samples = struct.unpack_from(f"<{(len(wav) - 44) // 2}h", wav, 44)
        loud = {i % 6 for i, v in enumerate(samples) if v}
        self.assertEqual(loud, {2})  # FL FR FC LFE RL RR: FC is index 2

    def test_layout_names(self):
        self.assertEqual([c["name"] for c in ls.names("7.1")][-4:], ["Rear left", "Rear right", "Side left", "Side right"])
        with self.assertRaises(ValueError):
            ls.Speakers(mock=True).play("5.1", "SL")  # no side speakers in 5.1


if __name__ == "__main__":
    unittest.main()
