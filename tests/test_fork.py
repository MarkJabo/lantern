import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import hashlib
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import lantern_fork  # noqa: E402


class StreamBinary(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.bin = Path(self.d) / "moonlight"
        self.bin.write_text("#!/bin/sh\n")
        os.chmod(self.bin, 0o755)
        self.gone = str(Path(self.d) / "not-installed")

    def conf(self, binary=None):
        (Path(self.d) / "moonlight-fork.json").write_text(json.dumps({"binary": str(binary or self.bin)}))

    def pick(self, settings, default=None):
        return lantern_fork.stream_binary(self.d, settings, "moonlight-qt", default or self.gone)

    def test_default_is_stock(self):
        self.assertEqual(self.pick({}, str(self.bin)), "moonlight-qt")
        self.assertEqual(self.pick({"moonlight_build": "standard"}, str(self.bin)), "moonlight-qt")

    def test_installed_build_is_used_without_a_config(self):
        self.assertEqual(self.pick({"moonlight_build": "haptics"}, str(self.bin)), str(self.bin))

    def test_config_points_elsewhere(self):
        self.conf()
        self.assertEqual(self.pick({"moonlight_build": "haptics"}), str(self.bin))

    def test_not_installed_is_stock(self):
        self.assertEqual(self.pick({"moonlight_build": "haptics"}), "moonlight-qt")
        self.assertIsNone(lantern_fork.binary(self.d, self.gone))

    def test_missing_binary_is_stock(self):
        self.conf(binary=Path(self.d) / "gone")
        self.assertEqual(self.pick({"moonlight_build": "haptics"}, str(self.bin)), "moonlight-qt")

    def test_broken_config_is_stock(self):
        for text in ("{not json", "[1, 2]"):
            (Path(self.d) / "moonlight-fork.json").write_text(text)
            self.assertEqual(self.pick({"moonlight_build": "haptics"}, str(self.bin)), "moonlight-qt")

    def test_clean_only_with_the_build(self):
        self.assertEqual(lantern_fork.clean(self.d, "haptics", self.gone), (False, "haptics"))
        self.assertEqual(lantern_fork.clean(self.d, "haptics", str(self.bin)), (True, "haptics"))
        self.assertFalse(lantern_fork.clean(self.d, "rm -rf", str(self.bin))[0])


@unittest.skipUnless(shutil.which("bash") and shutil.which("sha256sum") and shutil.which("curl")
                     and sys.platform.startswith("linux"), "needs Linux with bash, curl and sha256sum")
class LanternHaptics(unittest.TestCase):
    """lib/lantern-haptics, run for real against a local build, with apt-get stubbed."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.dir = self.d / "opt" / "moonlight-haptics"
        self.wp = self.d / "wireplumber"
        self.apt_log = self.d / "apt.log"
        stub = self.d / "apt-get"
        stub.write_text(f'#!/bin/sh\necho "$@" >> {self.apt_log}\n')
        os.chmod(stub, 0o755)
        self.env = dict(os.environ, LANTERN_HAPTICS_DIR=str(self.dir), LANTERN_WP_DIR=str(self.wp),
                        LANTERN_APT_GET=str(stub), LANTERN_SKIP_OS_CHECK="1")

    def build(self, version, corrupt=False):
        src = self.d / f"src-{version}" / "moonlight-haptics"
        (src / "bin").mkdir(parents=True)
        (src / "bin" / "moonlight").write_text(f"#!/bin/sh\necho {version}\n")
        os.chmod(src / "bin" / "moonlight", 0o755)
        (src / "VERSION").write_text(version + "\n")
        tgz = self.d / f"build-{version}.tar.gz"
        with tarfile.open(tgz, "w:gz") as t:
            t.add(src, arcname="moonlight-haptics")
        sha = hashlib.sha256(tgz.read_bytes()).hexdigest()
        if corrupt:
            sha = "0" * 64
        pin = self.d / f"pin-{version}.json"
        pin.write_text(json.dumps({"version": version, "url": tgz.as_uri(), "sha256": sha,
                                   "codename": "trixie", "packages": ["libsdl2-2.0-0", "libxss1"]}))
        return pin

    def run_it(self, *args):
        return subprocess.run(["bash", str(ROOT / "lib" / "lantern-haptics"), *args],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def test_on_installs_checks_and_adds_the_rule(self):
        r = self.run_it("on", str(self.build("1.0-lantern1")))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("INSTALLED=1.0-lantern1", r.stdout)
        self.assertTrue(os.access(self.dir / "bin" / "moonlight", os.X_OK))
        self.assertIn("libsdl2-2.0-0 libxss1", self.apt_log.read_text())
        rule = (self.wp / "51-lantern-dualsense-audio-off.conf").read_text()
        self.assertIn("Sony_Interactive_Entertainment_DualSense", rule)
        self.assertIn("device.disabled = true", rule)

    def test_upgrade_replaces_the_build(self):
        self.run_it("on", str(self.build("1.0-lantern1")))
        r = self.run_it("on", str(self.build("1.1-lantern1")))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.dir / "VERSION").read_text().strip(), "1.1-lantern1")
        self.assertFalse(Path(str(self.dir) + ".old").exists())

    def test_bad_checksum_keeps_what_was_there(self):
        self.run_it("on", str(self.build("1.0-lantern1")))
        r = self.run_it("on", str(self.build("2.0-lantern1", corrupt=True)))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("ERROR=the downloaded haptics build didn't match its checksum", r.stdout)
        self.assertEqual((self.dir / "VERSION").read_text().strip(), "1.0-lantern1")

    def test_off_removes_build_and_rule(self):
        self.run_it("on", str(self.build("1.0-lantern1")))
        r = self.run_it("off")
        self.assertEqual(r.returncode, 0)
        self.assertFalse(self.dir.exists())
        self.assertFalse((self.wp / "51-lantern-dualsense-audio-off.conf").exists())

    def test_status(self):
        pin = self.build("1.0-lantern1")
        self.assertIn("INSTALLED=\n", self.run_it("status", str(pin)).stdout)
        self.run_it("on", str(pin))
        out = self.run_it("status", str(pin)).stdout
        self.assertIn("INSTALLED=1.0-lantern1", out)
        self.assertIn("AVAILABLE=1.0-lantern1", out)

    def test_shipped_pin_is_well_formed(self):
        pin = json.loads((ROOT / "lib" / "haptics-build.json").read_text())
        self.assertRegex(pin["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(pin["url"].startswith("https://github.com/MarkJabo/lantern/releases/download/"))
        self.assertIn(pin["version"], pin["url"])
        self.assertEqual(pin["codename"], "trixie")


if __name__ == "__main__":
    unittest.main()
