"""Mock-only host diagnostic tests: no hardware is opened by this suite."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

_path = Path(__file__).resolve().parents[1] / "tools/host_probe.py"
_spec = importlib.util.spec_from_file_location("host_probe", _path)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


class HostProbeTest(unittest.TestCase):
    def test_sysfs_discovery_does_not_collect_serial(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            usb = root / "bus/usb/devices/1-2"
            usb.mkdir(parents=True)
            (usb / "idVendor").write_text("0bb4\n")
            (usb / "idProduct").write_text("0309\n")
            (usb / "serial").write_text("PRIVATE-NOT-TO-BE-COLLECTED")
            hid = root / "class/hidraw/hidraw123/device"
            hid.mkdir(parents=True)
            (hid / "uevent").write_text("HID_ID=0003:00000BB4:00000309\nHID_UNIQ=PRIVATE\n")
            result = probe.discover(root)
            self.assertEqual(result["htc_hid"][0]["node"], "/dev/hidraw123")
            self.assertFalse(result["tobii_camera_present"])
            self.assertNotIn("PRIVATE", json.dumps(result))

    def test_tracker_inventory_reports_usb_interfaces_before_video_or_hid_nodes_exist(self):
        from sranipal_linux.probe import probe as inventory
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            usb = root/'bus/usb/devices/2-5'
            interface = usb/'2-5:1.1'
            interface.mkdir(parents=True)
            (usb/'idVendor').write_text('0bb4')
            (usb/'idProduct').write_text('0321')
            (usb/'authorized').write_text('1')
            (usb/'serial').write_text('PRIVATE')
            (interface/'bInterfaceClass').write_text('0e')
            other = usb.parent/'2-6'
            other.mkdir()
            (other/'idVendor').write_text('046d')
            (other/'idProduct').write_text('0893')
            for driver in (None,'uvcvideo'):
                if driver:
                    (interface/'driver').symlink_to('../../../../drivers/'+driver)
                status = inventory(root)
                self.assertEqual(status['nodes'],[])
                device, = status['usb']
                self.assertEqual((device['id'],device['role'],device['authorized']),
                                 ('0bb4:0321','VIVE Facial Tracker','1'))
                self.assertEqual(device['interfaces'],[{'interface':'2-5:1.1','class':'0e','driver':driver}])
                self.assertNotIn('PRIVATE',json.dumps(status))

    def test_read_only_flags_and_bounded_capture(self):
        packet = b"\x03\xd0\x2c" + bytes(61)
        with patch.object(probe.os, "open", return_value=123) as opened, \
             patch.object(probe.os, "read", return_value=packet), \
             patch.object(probe.os, "close") as closed, \
             patch.object(probe.select, "select", return_value=([123], [], [])):
            result = probe.read_status([{"node": "/dev/hidraw123"}])
            flags = opened.call_args.args[1]
            self.assertEqual(flags & os.O_ACCMODE, os.O_RDONLY)
            self.assertTrue(flags & os.O_NONBLOCK)
            self.assertEqual(result[0]["reports"], 64)
            self.assertEqual(result[0]["status_03d02c"], 64)
            self.assertEqual(result[0]["headers_first_3_bytes"], {"03d02c": 64})
            closed.assert_called_once_with(123)

    def test_output_refuses_overwrite_before_discovery(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "existing.json"
            out.write_text("unchanged")
            with patch.object(probe, "discover") as discovery:
                with self.assertRaises(FileExistsError):
                    probe.main(["--output", str(out)])
                discovery.assert_not_called()
            self.assertEqual(out.read_text(), "unchanged")


if __name__ == "__main__":
    unittest.main()
