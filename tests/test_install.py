"""The installer writes user-owned launchers and never imports the test rig into the repo."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.checkout = home / "repo with spaces"
        self.config = home / "configuration"
        self.data = home / "user files"
        self.rig = self.config / "vrchat-session-linux/rig.json"
        shutil.copytree(ROOT / "launcher", self.checkout / "launcher")
        shutil.copy2(ROOT / "install.py", self.checkout)

    def install(self, *args, check=True):
        return subprocess.run(
            [sys.executable, self.checkout / "install.py", "--no-reload", *args],
            env=os.environ | dict(XDG_CONFIG_HOME=str(self.config), XDG_DATA_HOME=str(self.data)),
            cwd=self.checkout.parent, capture_output=True, text=True, check=check, timeout=10,
        )

    def test_moveable_entries_and_no_rig_defaults(self):
        self.install()
        self.assertFalse(self.rig.exists())
        entries = list((self.data / "applications").glob("*.desktop"))
        self.assertEqual(len(entries), 2)
        for file in entries + [self.config / "systemd/user/vrchat-session-linux.service"]:
            text = file.read_text()
            self.assertIn(f'"{self.checkout}/launcher/', text)
            self.assertNotIn("@LAUNCHER@", text)
        if shutil.which("desktop-file-validate"):
            subprocess.run(["desktop-file-validate", *entries], check=True)

    def test_preserve_private_settings_and_disable_or_restore_discovery(self):
        self.install("--profile", "example-id", "--stations", "9", "--controllers", "0")
        saved = self.rig.read_text()
        self.assertEqual(stat.S_IMODE(self.rig.stat().st_mode), 0o600)
        self.install()
        self.assertEqual(self.rig.read_text(), saved)
        self.install("--no-manage-stations")
        self.assertFalse(json.loads(self.rig.read_text())["manage_stations"])
        self.install("--discover-stations")
        data = json.loads(self.rig.read_text())
        self.assertTrue(data["manage_stations"])
        self.assertNotIn("stations", data)
        self.assertEqual(data["profile"], "example-id")
        self.assertFalse(list(self.checkout.rglob("rig.json")))

    def test_invalid_input_never_overwrites_settings(self):
        self.install("--no-manage-stations")
        saved = self.rig.read_text()
        for option, value in (("--stations", "0"), ("--trackers", "-1"), ("--profile", "../bad")):
            self.assertNotEqual(self.install(option, value, check=False).returncode, 0)
            self.assertEqual(self.rig.read_text(), saved)
