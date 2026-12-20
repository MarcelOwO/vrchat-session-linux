"""Hardware-free desktop, service-event and audio checks."""
from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "launcher"))
import session_audio as audio
from session_state import Session


def snapshot(*events, **overrides):
    status = dict(unit="active", result="success", id="a" * 32, log="", output="",
                  events="".join(f"@vrchat {line}\n" for line in events))
    return json.dumps(status | overrides)


class EventTests(unittest.TestCase):
    def test_inventory_and_station_progress(self):
        for size in range(1, 10):
            with self.subTest(size=size):
                counts = f"station_count {size}"
                lines = [f"station-{i}: confirmed awake" for i in range(size - 1)]
                data = snapshot(counts, "phase stations", output="\n".join(lines + lines))
                self.assertEqual(Session.parse(data).stations, f"{size - 1} of {size} awake")
                for state in ("awake", "asleep"):
                    data = snapshot(counts, "stations " + state)
                    self.assertEqual(Session.parse(data).stations, f"{size} of {size} {state}")

    def test_power_management_opt_out(self):
        s = Session.parse(snapshot("station_count 0", "phase confirm"))
        self.assertEqual(s.step("stations", ""), ("Power management off", "idle"))

    def test_absent_and_zero_requirements_do_not_invent_minimums(self):
        for requirements in ([], ["requirements 0 0"]):
            s = Session.parse(snapshot(*requirements, "phase confirm", "devices 0 1"))
            self.assertEqual(s.required_devices(), "")
            self.assertNotRegex(s.headline()[1], r"\d")
            self.assertEqual(s.devices, "0 controllers · 1 tracker")

    def test_partial_and_full_requirements(self):
        s = Session.parse(snapshot("requirements 0 6", "phase confirm"))
        self.assertEqual(s.required_devices(), "6 trackers")
        self.assertIn(s.required_devices(), s.headline()[1])
        s = Session.parse(snapshot("requirements 1 5", "phase monado", "devices 0 0", "devices 1 4"))
        self.assertEqual(s.required_devices(), "1 controller and 5 trackers")
        self.assertEqual(s.devices, "1 / 1 controller · 4 / 5 trackers")


class LocalPreferences(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(audio, "CONFIG", root / "settings" / "audio.json"))
        self.record = root / "restore"


class AudioTests(LocalPreferences):
    def setUp(self):
        super().setUp()
        self.current = "primary"
        self.outputs = {
            "primary": {"description": "Desk"},
            "wearable": {"description": "Headset"},
            "other": {"description": "External"},
        }
        self.stack.enter_context(patch.object(audio, "pactl", self.pactl))
        self.stack.enter_context(patch.object(audio, "hdmi_devices", return_value={}))

    def pactl(self, *args):
        if args == ("-f", "json", "list", "sinks"):
            return json.dumps([dict(name=name, **props) for name, props in self.outputs.items()])
        if args == ("get-default-sink",):
            return self.current
        if args[0] == "set-default-sink":
            self.current = args[1]
            return ""
        self.fail(f"Unexpected audio command {args}")

    def test_discovery_only_labels_outputs(self):
        for number in range(6):
            port = f"HDMI {number}"
            self.outputs["other"]["properties"] = {"alsa.card": "9", "alsa.device": str(number)}
            audio.hdmi_devices.return_value = {(9, number): port}
            found = audio.inventory()
            self.assertEqual(set(found), {"choices", "default"})
            self.assertEqual(found["choices"]["other"], f"{port} · External")
            self.assertEqual(audio.preferences(), (False, ""))
            self.assertIsNone(audio.route("start", self.record))
            self.assertFalse(self.record.exists())

    def test_saved_name_survives_label_and_order_changes(self):
        audio.store(audio.CONFIG, {"sink": "wearable", "auto": True})
        self.outputs = dict(reversed(self.outputs.items()))
        self.outputs["wearable"]["description"] = "Renamed"
        audio.route("start", self.record)
        self.assertEqual(self.current, "wearable")
        audio.route("restore", self.record)
        self.assertEqual(self.current, "primary")
        self.assertFalse(self.record.exists())

    def test_manual_switch_and_override(self):
        audio.store(audio.CONFIG, {"sink": "wearable", "auto": False})
        audio.route("start", self.record)
        self.assertEqual(self.current, "primary")
        audio.route("switch", self.record)
        self.assertEqual(self.current, "wearable")
        self.current = "other"
        audio.route("restore", self.record)
        self.assertEqual(self.current, "other")
        self.assertFalse(self.record.exists())

    def test_missing_sink_never_selects_another(self):
        audio.store(audio.CONFIG, {"sink": "missing", "auto": True})
        with self.assertRaisesRegex(ValueError, "unavailable"):
            audio.route("start", self.record)
        self.assertEqual(self.current, "primary")
        self.assertFalse(self.record.exists())


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 unavailable")
class WindowTests(LocalPreferences):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, QT_QPA_PLATFORMTHEME="basic", QT_QPA_PLATFORM="offscreen"):
            import vrchat_desktop as ui
            cls.app = ui.QApplication.instance() or ui.application()

        class FakeWindow(ui.Window):
            def launch(self, key, args, callback, timeout=9):
                if key == "command":
                    self.command_args = args[1:]
                    callback(0, "", "")
                elif key == "audio":
                    callback(0, json.dumps({"default": "desk", "choices": {
                        "desk": "Desk", "wearable": "Headset"}}), "")
                elif key == "status" and self.session.phase == "checking":
                    callback(0, snapshot(unit="inactive", id=""), "")

        cls.window_type = FakeWindow

    def window(self):
        window = self.window_type()
        self.addCleanup(window.close)
        window.poll.stop()
        window.audio_poll.stop()
        window.show()
        self.app.processEvents()
        return window

    def test_choose_save_reopen_and_disconnect(self):
        first = self.window()
        panel = first.panel
        self.assertEqual(panel.outputs.currentIndex(), -1)
        self.assertFalse(panel.auto.isEnabled())
        self.assertFalse(audio.CONFIG.exists())
        panel.outputs.setCurrentIndex(panel.outputs.findData("wearable"))
        panel.outputs.activated.emit(panel.outputs.currentIndex())
        panel.auto.click()
        first.close()
        self.assertEqual(audio.preferences(), (True, "wearable"))
        reopened = self.window()
        self.assertEqual(reopened.panel.outputs.currentData(), "wearable")
        self.assertTrue(reopened.panel.auto.isChecked())
        reopened.audio_received(0, json.dumps({"default": "desk", "choices": {"desk": "Desk"}}), "")
        self.assertIn("Unavailable", reopened.panel.outputs.currentText())
        self.assertEqual(audio.preferences(), (True, "wearable"))

    def test_reattached_overlay_and_tracking(self):
        window = self.window()
        panel = window.panel
        events = ["phase running", "overlay running"]
        tracking = {"eye": {"state": "tracking"}, "face": {"state": "waiting"}}
        window.received(0, snapshot(*events, tracking=tracking), "")
        self.assertEqual(panel.channels["eye"][0].text(), "Tracking")
        self.assertEqual(panel.channels["face"][0].text(), "Waiting")
        self.assertTrue(panel.restart.isEnabled())
        panel.restart.click()
        self.assertEqual(window.command_args, ["restart-wayvr", window.session.id])
        self.assertFalse(panel.restart.isEnabled())
        events += ["handled restart-wayvr", "overlay unavailable"]
        window.received(0, snapshot(*events), "")
        self.assertEqual(panel.restart.text(), "Start WayVR")
        self.assertTrue(panel.restart.isEnabled())
        window.received(0, snapshot(*events, "overlay external"), "")
        self.assertFalse(panel.restart.isEnabled())


if __name__ == "__main__":
    unittest.main()
