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


class SoundChoice(unittest.TestCase):
    def setUp(self):
        self.tv = dict(ls.parse_eld(ELD_STEREO_TV), card=1)       # stereo PCM, 5.1 only as Dolby Digital
        self.avr = dict(ls.parse_eld(ELD_RECEIVER), card=1)       # 8-channel PCM
        self.plain = {"formats": [], "pcm_channels": 2, "card": 1}

    def test_only_what_the_tv_can_play_is_offered(self):
        self.assertEqual(ls.sound_options(self.tv, 2), ["stereo", "surround"])
        self.assertEqual(ls.sound_options(self.plain, 2), ["stereo"])
        self.assertEqual(ls.sound_options(self.avr, 8), ["stereo", "surround", "pcm71"])
        self.assertEqual(ls.sound_options(None, None), ["stereo"])

    def test_surround_asks_the_pc_for_71_and_sends_dolby_digital(self):
        self.assertEqual(ls.sound_plan("surround", self.tv, 2), {"sound": "surround", "audio": "7.1-surround", "card": 1})

    def test_no_choice_leads_to_an_impossible_combination(self):
        for tv, out in ((self.tv, 2), (self.avr, 8), (self.plain, 2), (None, None)):
            for choice in ls.SOUND_OPTIONS:
                p = ls.sound_plan(choice, tv, out)
                self.assertIn(p["sound"], ls.sound_options(tv, out))
                if p["card"] is None and p["audio"] != "stereo":
                    self.assertGreaterEqual(out, int(p["audio"][0]) + 1)
        self.assertEqual(ls.sound_plan("pcm71", self.tv, 2)["card"], 1)  # the nearest possible

    def test_old_settings(self):
        m = ls.migrate_sound
        self.assertEqual(m({"audio": "7.1-surround", "surround_format": "dolby"}), "surround")
        self.assertEqual(m({"audio": "5.1-surround", "surround_format": "pcm"}), "stereo")
        self.assertEqual(m({"audio": "stereo", "surround_format": "dolby"}), "stereo")
        self.assertEqual(m({"sound": "surround", "audio": "stereo"}), "surround")
        self.assertEqual(m({}), "stereo")


class DolbyDigital(unittest.TestCase):
    def test_takes_dolby(self):
        self.assertTrue(ls.takes_dolby(ls.parse_eld(ELD_STEREO_TV)))
        self.assertFalse(ls.takes_dolby(ls.parse_eld(ELD_RECEIVER)))  # DD+ only, no plain AC-3 listed
        self.assertFalse(ls.takes_dolby(None))

    def test_alsa_device_encodes_to_that_cards_hdmi(self):
        conf = ls.alsa_conf(1)
        self.assertIn("type a52", conf)
        self.assertIn("channels 6", conf)
        self.assertIn('slavepcm "hdmi:CARD=1,AES0=0x06"', conf)  # marked as not plain audio
        self.assertIn("type plug", conf)  # any format and access from the game

    def test_alsa_order_for_the_encoder(self):
        # ALSA 5.1: FL FR RL RR FC LFE. Center is the fifth channel, rear left the third.
        for ch, slot in (("FC", 4), ("RL", 2), ("LFE", 5)):
            wav = ls.tone("5.1", ch, seconds=0.05, order=ls.ALSA_ORDER_51)
            samples = struct.unpack_from(f"<{(len(wav) - 44) // 2}h", wav, 44)
            self.assertEqual({i % 6 for i, v in enumerate(samples) if v}, {slot}, ch)

    def test_card_reported_off_but_still_playing_is_switched_off_for_real(self):
        import tempfile
        from unittest import mock
        state, calls = {"open": True}, []

        def set_profile(dev, idx):
            calls.append(idx)
            if idx == 0 and calls[-2:] == [1, 0]:  # off only works after on
                state["open"] = False
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(ls.os.environ, {"XDG_RUNTIME_DIR": d}), \
                mock.patch.object(ls, "pw_card", lambda card: (49, 0, 0, 1)), \
                mock.patch.object(ls, "_set_profile", set_profile), \
                mock.patch.object(ls, "output_open", lambda card: state["open"]):
            hold = ls.CardHold(1)
            self.assertTrue(hold.acquire())
            self.assertEqual(calls, [1, 0])
            hold.release()
            self.assertEqual(calls, [1, 0, 1])  # and the launcher gets its sound back

    def test_knows_when_the_output_is_still_taken(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            st = Path(d, "card1/pcm0p/sub0")
            st.mkdir(parents=True)
            self.assertIsNone(ls.output_open(1, d))
            (st / "status").write_text("closed\n")
            self.assertIs(ls.output_open(1, d), False)
            (st / "status").write_text("state: RUNNING\nowner_pid   : 1270\n")
            self.assertIs(ls.output_open(1, d), True)

    def test_lead_in_is_silent(self):
        wav = ls.tone("5.1", "RL", seconds=0.1, lead=0.5)
        samples = struct.unpack_from(f"<{(len(wav) - 44) // 2}h", wav, 44)
        first = int(ls.RATE * 0.5) * 6
        self.assertFalse(any(samples[:first]))
        self.assertEqual({i % 6 for i, v in enumerate(samples) if v}, {4})

    def test_finds_pipewires_card_and_restores_it_after_a_crash(self):
        import json
        import tempfile
        from unittest import mock
        dump = json.dumps([{"id": 49, "type": "PipeWire:Interface:Device", "info": {
            "props": {"api.alsa.card": "1"},
            "params": {"Profile": [{"index": 1}], "EnumProfile": [{"index": 0, "name": "off"},
                                                                  {"index": 1, "name": "output:hdmi-stereo"}]}}}])
        calls = []
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(ls.os.environ, {"XDG_RUNTIME_DIR": d}), \
                mock.patch.object(ls.subprocess, "run", return_value=mock.Mock(stdout=dump)), \
                mock.patch.object(ls, "_set_profile", lambda dev, idx: calls.append((str(dev), str(idx)))), \
                mock.patch.object(ls, "output_open", lambda card: False), \
                mock.patch("time.sleep"):
            self.assertEqual(ls.pw_card(1), (49, 1, 0, 1))
            hold = ls.CardHold(1)
            hold.acquire()  # ...and the process dies here
            self.assertEqual(calls, [("49", "0")])
            self.assertTrue(ls.restore_released())  # the session gives the card back
            self.assertEqual(calls[-1], ("49", "1"))
            self.assertFalse(ls.restore_released())  # only once


if __name__ == "__main__":
    unittest.main()
