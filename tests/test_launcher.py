"""Portable launcher checks using temporary XDG directories and fake peripherals."""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


LAUNCHER = Path(__file__).resolve().parents[1] / "launcher"


def stations(size):
    # Locally administered addresses, generated in lowercase to test normalization.
    return [
        dict(name=f"LHB-{i}", address=(b"\x02\xff" + i.to_bytes(4, "big")).hex(":"), managed=True)
        for i in range(size)
    ]


def write(path, content="", *, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    if executable:
        path.chmod(0o755)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        self.bin = root / "bin"
        self.runtime = root / "run"
        self.runtime.mkdir()
        self.rig = root / "config/vrchat-session-linux/rig.json"
        self.inventory = root / "inventory"
        self.calls = root / "calls"
        self.app = root / "test checkout/start-vrchat.sh"
        self.app.parent.mkdir()
        shutil.copy2(LAUNCHER / self.app.name, self.app)
        self.env = {
            "HOME": str(root), "PATH": os.pathsep.join((str(self.bin), os.defpath)),
            "XDG_RUNTIME_DIR": str(self.runtime), "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "data"), "XDG_STATE_HOME": str(root / "state"),
            "PYTHONPATH": str(self.bin), "PYTHONNOUSERSITE": "1",
            "CALLS": str(self.calls), "INVENTORY": str(self.inventory),
        }
        write(self.bin / "dbus.py")  # Import-only dependency of the preflight probe.
        for name in ("envision", "steam", "wayvr", "hyprctl", "pgrep", "pkill", "systemd-run"):
            write(self.bin / name, "#!/bin/sh\nexit 1\n", executable=True)
        write(self.bin / "lighthouse-manager", """#!/bin/sh
echo "list" >> "$CALLS"
cat "$INVENTORY"
""", executable=True)
        write(self.app.with_name("start-rust-face-tracking"),
              '#!/bin/sh\n[ "$1" = --check ]\n', executable=True)
        write(self.app.with_name("lighthouse-power.py"), """import os, sys
with open(os.environ["CALLS"], "a") as log:
    print(*sys.argv[1:], file=log)
""")
        write(root / "config/envision/envision.json", json.dumps({
            "profiles_enabled": True,
            "global_preferences": {"xrservice_type": "Monado", "ovr_comp": "Xrizer"},
        }))
        self.monado = root / "data/envision/prefixes/lighthouse_default"
        self.xrizer = root / "data/envision/ovr_comp/target/release"
        write(self.monado / "bin/monado-ctl", "#!/bin/sh\nexit 1\n", executable=True)
        write(self.monado / "share/openxr/1/openxr_monado.json", "{}")
        write(self.xrizer / "bin/linux64/vrclient.so")
        write(self.inventory, json.dumps(stations(1)))

    def launch(self, *, check=False, success=True):
        # The line-based CLI reports events without a running desktop service.
        # Cancel at the device prompt so actual XR startup is never needed.
        write(self.calls)
        result = subprocess.run(
            [self.app, "--check" if check else "--quickshell"],
            env=self.env, cwd=self.root, input="cancel\n",
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stdout + result.stderr)
        return result.stdout.splitlines(), self.calls.read_text().splitlines()

    def test_inventory_sets_counts_and_drives_matching_shutdown(self):
        for size in range(1, 7):
            with self.subTest(size=size):
                inventory = stations(size)
                write(self.inventory, json.dumps(inventory))
                events, calls = self.launch()
                addresses = " ".join(item["address"].upper() for item in inventory)
                self.assertEqual(calls, ["list", f"on {addresses}", f"off {addresses}"])
                self.assertIn(f"@vrchat station_count {size}", events)
                self.assertIn("@vrchat requirements 0 0", events)
                self.assertIn("@vrchat stations asleep", events)

    def test_preflight_supports_prefixed_inventory_without_power_commands(self):
        listing = json.dumps(stations(5), indent=2)
        write(self.inventory, f"fixture DEBUG {listing}\nend of log\n")
        _, calls = self.launch(check=True)
        self.assertEqual(calls, ["list"])

    def test_invalid_inventory_never_controls_power(self):
        item = stations(1)[0]
        duplicate = item | {"address": item["address"].upper()}
        for listing in ([], [item, duplicate], [item | {"managed": False}],
                        [item | {"name": "unknown"}], [item | {"address": "malformed"}]):
            with self.subTest(listing=listing):
                write(self.inventory, json.dumps(listing))
                _, calls = self.launch(success=False)
                self.assertEqual(calls, ["list"])

    def test_local_inventory_guard_and_optional_minimums(self):
        for size in range(1, 5):
            with self.subTest(size=size):
                settings = {"stations": size, "controllers": size - 1, "trackers": size + 1}
                write(self.rig, json.dumps(settings))
                write(self.inventory, json.dumps(stations(size + 1)))
                _, calls = self.launch(success=False)
                self.assertEqual(calls, ["list"])
                write(self.inventory, json.dumps(stations(size)))
                events, _ = self.launch()
                self.assertIn(f"@vrchat requirements {size - 1} {size + 1}", events)

    def test_disabled_management_skips_bluetooth_dependencies(self):
        self.app.with_name("lighthouse-power.py").unlink()
        write(self.rig, json.dumps({"manage_stations": False}))
        events, calls = self.launch()
        self.assertEqual(calls, [])
        self.assertIn("@vrchat station_count 0", events)
        self.assertIn("@vrchat phase confirm", events)
        self.assertNotIn("@vrchat phase stations", events)

    def test_invalid_settings_fail_before_device_access(self):
        for settings in ([], {"controllers": -1}, {"controllers": 1.5}, {"trackers": True},
                         {"stations": 0}, {"trackers": "many"}, {"manage_stations": "false"},
                         {"monado_dir": "relative"}, {"profile": "../invalid"}):
            with self.subTest(settings=settings):
                write(self.rig, json.dumps(settings))
                _, calls = self.launch(success=False)
                self.assertEqual(calls, [])

    def test_custom_build_directories_survive_spaces(self):
        monado = self.monado.rename(self.root / "custom runtime")
        xrizer = self.xrizer.rename(self.root / "custom bridge")
        write(self.rig, json.dumps({"profile": "fixture-profile",
                                    "monado_dir": str(monado), "xrizer_dir": str(xrizer)}))
        self.launch(check=True)

    def test_legacy_and_primary_locks_are_both_respected(self):
        legacy = self.root / "other launcher"
        legacy.touch()
        write(self.rig, json.dumps({"legacy_lock": str(legacy)}))
        for lock in (legacy, self.runtime / "vrchat-session-linux.lock"):
            with self.subTest(lock=lock.name), lock.open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                _, calls = self.launch(success=False)
                self.assertFalse(any(line.startswith(("on ", "off ")) for line in calls))
        self.launch()


class PowerHelperTests(unittest.TestCase):
    def test_parser_accepts_variable_distinct_addresses_without_contacting_bluez(self):
        spec = importlib.util.spec_from_file_location("power", LAUNCHER / "lighthouse-power.py")
        power = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"dbus": Mock(), "dbus.mainloop.glib": Mock()}):
            spec.loader.exec_module(power)
        with patch.object(power, "run", return_value=True) as run, patch.object(power.signal, "signal"):
            for size in range(1, 7):
                addresses = [s["address"] for s in stations(size)]
                with self.subTest(size=size), patch.object(sys, "argv", ["power", "on", *addresses]):
                    self.assertEqual(power.main(), 0)
                    self.assertEqual(run.call_args.args[1], [a.upper() for a in addresses])
            run.reset_mock()
            address = stations(1)[0]["address"]
            for invalid in ([], ["bad"], [address, address.upper()]):
                with self.subTest(invalid=invalid), patch.object(sys, "argv", ["power", "off", *invalid]):
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
                        power.main()
                    self.assertEqual(err.exception.code, 2)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
