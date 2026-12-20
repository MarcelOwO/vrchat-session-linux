"""Mock transport tests. No physical device is opened or written."""
import errno
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from sranipal_linux import hid_control as control
from sranipal_linux.eye_hid import build_keepalive,build_status_request

VALID = b"\x03\xd0\x2c" + bytes(59) + b"\x12\x34"

def identity_ioctl(fd, command, data, mutate):
    if command == control.HIDIOCGRAWINFO:
        data[:] = struct.pack("=IHH", 3, 0x0bb4, 0x0309)
        return 0
    return 64

class HidControlTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "requires local compiler for host-header ioctl verification")
    def test_ioctl_numbers_match_host_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, binary = Path(tmp)/"constants.c", Path(tmp)/"constants"
            source.write_text('#include <sys/ioctl.h>\n#include <linux/hidraw.h>\n#include <stdio.h>\nint main(void){printf("%lu %lu %lu %lu %lu",(unsigned long)HIDIOCGRAWINFO,(unsigned long)HIDIOCSFEATURE(64),(unsigned long)HIDIOCGRAWUNIQ(256),(unsigned long)HIDIOCGRDESCSIZE,(unsigned long)HIDIOCGRDESC);}\n')
            subprocess.run(["gcc", str(source), "-o", str(binary)], check=True, capture_output=True)
            values = subprocess.check_output([str(binary)], text=True)
        self.assertEqual(tuple(map(int, values.split())), (control.HIDIOCGRAWINFO, control.HIDIOCSFEATURE64,control.HIDIOCGRAWUNIQ256,control.HIDIOCGRDESCSIZE,control.HIDIOCGRDESC))

    def test_verified_identity_read_only_and_cleanup(self):
        with patch.object(control.os, "open", return_value=123) as opened, \
             patch.object(control.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), \
             patch.object(control.fcntl, "ioctl", side_effect=identity_ioctl) as ioctl, \
             patch.object(control.os, "close") as closed:
            with control.LinuxHid("/dev/hidraw123") as hid:
                with self.assertRaises(PermissionError):
                    hid.send_feature(build_keepalive(b"SYNTHETIC", VALID))
            hid.close()
            self.assertEqual(opened.call_args.args[1] & os.O_ACCMODE, os.O_RDONLY)
            self.assertTrue(opened.call_args.args[1] & os.O_NOFOLLOW)
            self.assertEqual(ioctl.call_count, 1)
            closed.assert_called_once_with(123)

    def test_opened_status_collection_rechecked_even_with_matching_usb_id(self):
        def report_ioctl(fd,command,data,mutate):
            if command == control.HIDIOCGRAWINFO:
                return identity_ioctl(fd,command,data,mutate)
            if command == control.HIDIOCGRDESCSIZE:
                data[:] = struct.pack('=I',len(descriptor))
            else:
                self.assertEqual(command,control.HIDIOCGRDESC)
                self.assertEqual(struct.unpack_from('=I',data)[0],len(descriptor))
                data[4:4+len(descriptor)] = descriptor
            return 0
        with patch.object(control.os,'open',return_value=17), patch.object(control.os,'fstat',
                 return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), patch.object(control.os,'close'), patch.object(
                 control.fcntl,'ioctl',side_effect=report_ioctl):
            with control.LinuxHid('/dev/hidraw7') as hid:
                descriptor = bytes.fromhex('06 00 ff 09 01 a1 01 c0')
                hid.require_status_usage()
                with self.assertRaisesRegex(ValueError,'feature report'):
                    hid.require_tracking_status_report()
                descriptor = bytes.fromhex('06 00 ff 09 01 a1 01 85 04 75 08 95 3f b1 82 c0')
                hid.require_tracking_status_report()
                descriptor = bytes.fromhex('06 00 ff 09 02 a1 01 c0')
                with self.assertRaisesRegex(ValueError,'status collection'):
                    hid.require_status_usage()

    def test_port_check_uses_sysfs_for_the_open_device_number(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            usb = root/'devices/1-2.3'
            interface = usb/'1-2.3:1.0'/'0003:0BB4:0309.1234'
            interface.mkdir(parents=True)
            (usb/'idVendor').write_text('0bb4')
            (usb/'idProduct').write_text('0309')
            (usb/'product').write_text('VIVE Pro\n')
            entry = root/'dev/char/240:7'
            entry.mkdir(parents=True)
            (entry/'device').symlink_to(interface)
            info = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(240,7))
            with patch.object(control.os,'open',return_value=123), patch.object(control.os,'fstat',return_value=info), patch.object(
                    control.fcntl,'ioctl',side_effect=identity_ioctl), patch.object(control.os,'close'):
                with control.LinuxHid('/dev/hidraw7') as hid:
                    hid.require_usb_port('1-2.3', sysfs=root)
                    with self.assertRaisesRegex(ValueError,'discovered USB port'):
                        hid.require_usb_port('1-2.4', sysfs=root)
                    (usb/'product').write_text('VIVE Pro Eye\n')
                    with self.assertRaisesRegex(ValueError, 'VIVE Pro product'):
                        hid.require_usb_port('1-2.3', sysfs=root)
                    (entry/'device').unlink()
                    with self.assertRaises(control.HidDisconnected):
                        hid.require_usb_port('1-2.3', sysfs=root)

    def test_wrong_device_closes_fd_without_sending(self):
        with patch.object(control.os, "open", return_value=123), \
             patch.object(control.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), \
             patch.object(control.fcntl, "ioctl", return_value=0) as ioctl, \
             patch.object(control.os, "close") as closed:
            with self.assertRaises(ValueError):
                control.LinuxHid("/dev/hidraw123", writable=True)
            self.assertEqual(ioctl.call_count, 1)
            closed.assert_called_once_with(123)

    def test_only_read_disconnect_gets_reconnect_classification(self):
        with patch.object(control.os,'open',return_value=123),\
             patch.object(control.os,'fstat',return_value=SimpleNamespace(st_mode=stat.S_IFCHR)),\
             patch.object(control.os,'close'),\
             patch.object(control.select,'select',return_value=([123],[],[])),\
             patch.object(control.time,'monotonic',return_value=0),\
             patch.object(control.fcntl,'ioctl',side_effect=identity_ioctl):
            with control.LinuxHid('/dev/hidraw123',writable=True) as hid:
                with patch.object(control.os,'read',side_effect=OSError(errno.ENODEV,'gone')):
                    with self.assertRaises(control.HidDisconnected):hid.read(1.)
                with patch.object(control.fcntl,'ioctl',side_effect=OSError(errno.ENODEV,'write failed')):
                    with self.assertRaises(OSError) as error:hid.send_feature(build_keepalive(b'SYNTHETIC',VALID))
                    self.assertNotIsInstance(error.exception,control.HidDisconnected)

    def test_sends_exact_feature_and_rejects_short_kernel_result(self):
        with patch.object(control.os, "open", return_value=123), \
             patch.object(control.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), \
             patch.object(control.fcntl, "ioctl", side_effect=identity_ioctl) as ioctl, \
             patch.object(control.os, "close"):
            with control.LinuxHid("/dev/hidraw123", writable=True) as hid:
                report = build_keepalive(b"SYNTHETIC", VALID)
                hid.send_feature(report)
                self.assertEqual(bytes(ioctl.call_args.args[2]), report)
                self.assertEqual(ioctl.call_args.args[1], control.HIDIOCSFEATURE64)
                ioctl.side_effect = None
                ioctl.return_value = 63
                with self.assertRaises(OSError):
                    hid.send_feature(report)

    def test_observation_never_sends_and_does_not_log_payload(self):
        transport = Mock()
        transport.read.side_effect = [b"bad", VALID, None]
        result = control.observe(transport)
        self.assertEqual((result["reports"], result["valid_status_reports"], result["ignored_reports"]), (2,1,1))
        transport.send_feature.assert_not_called()
        self.assertFalse(result["tracking_verified"])
        self.assertNotIn("1234", json.dumps(result))

    def test_rate_limit_fresh_status_and_no_false_tracking(self):
        transport = Mock()
        transport.read.side_effect = [VALID, VALID, VALID, None]
        with patch.object(control.time, "monotonic", return_value=0):
            result = control.observe(transport, serial=b"SYNTHETIC")
        self.assertEqual(result["feature_reports_sent"], 1)
        transport.send_feature.assert_called_once_with(build_keepalive(b"SYNTHETIC", VALID))
        self.assertFalse(result["tracking_verified"])

    def test_send_failure_stops_instead_of_retrying(self):
        transport = Mock()
        transport.read.return_value = VALID
        transport.send_feature.side_effect = OSError(errno.EIO, "failed")
        result = control.observe(transport, serial=b"SYNTHETIC")
        self.assertEqual(result["stop_reason"], "feature_send_failed")
        self.assertEqual(result["send_errno"], errno.EIO)
        self.assertEqual(result["feature_reports_sent"], 0)
        self.assertEqual(transport.read.call_count, 1)

    def test_read_failure_preserves_observations(self):
        transport = Mock()
        transport.read.side_effect = [VALID, OSError(errno.ENODEV, "disconnected")]
        result = control.observe(transport)
        self.assertEqual(result["valid_status_reports"], 1)
        self.assertEqual(result["stop_reason"], "read_failed")
        self.assertEqual(result["read_errno"], errno.ENODEV)

    def test_limits_validated_before_transport_io(self):
        transport = Mock()
        for value in (0, -1, 31, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                control.observe(transport, seconds=value)
        for value in (0, 4097, True):
            with self.assertRaises(ValueError):
                control.observe(transport, max_reports=value)
        transport.read.assert_not_called()

    def test_cli_does_not_touch_transport_when_output_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/"result.json"
            output.write_text("unchanged")
            with patch.object(control, "LinuxHid") as transport:
                with self.assertRaises(FileExistsError):
                    control.main(["--node", "/dev/hidraw123", "--output", str(output)])
                transport.assert_not_called()
            self.assertEqual(output.read_text(), "unchanged")

    def test_request_precedes_response_and_is_not_repeated(self):
        transport=Mock();transport.read.side_effect=[VALID,None]
        result=control.observe(transport,serial=b"SYNTHETIC",request_status=True)
        self.assertEqual([c.args[0] for c in transport.send_feature.call_args_list],
                         [build_status_request(),build_keepalive(b"SYNTHETIC",VALID)])
        self.assertEqual(result["status_requests_sent"],1)
        self.assertEqual(result["keepalive_responses_sent"],1)
        self.assertEqual(result["feature_reports_sent"],2)
        self.assertEqual(result["status_codes"],{"0":1})
        self.assertFalse(result["tracking_verified"])

    def test_failed_request_does_not_read_or_respond(self):
        transport=Mock();transport.send_feature.side_effect=OSError(errno.EIO,"failed")
        result=control.observe(transport,request_status=True)
        self.assertEqual(result["stop_reason"],"status_request_failed")
        self.assertEqual(result["status_requests_sent"],0)
        transport.read.assert_not_called()
        self.assertEqual(transport.send_feature.call_count,1)

    def test_serial_is_read_from_verified_fd_without_normalization(self):
        def ioctl(fd,command,data,mutate):
            if command==control.HIDIOCGRAWINFO:return identity_ioctl(fd,command,data,mutate)
            self.assertEqual(command,control.HIDIOCGRAWUNIQ256)
            data[:10]=b"Test-A0f9\0"
            return 10
        with patch.object(control.os,"open",return_value=123), \
             patch.object(control.os,"fstat",return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), \
             patch.object(control.fcntl,"ioctl",side_effect=ioctl),patch.object(control.os,"close"):
            with control.LinuxHid("/dev/hidraw123") as hid:
                self.assertEqual(hid.serial_bytes(),b"Test-A0f9")

    def test_hid_disappears_during_identity_or_serial_read(self):
        for failing in (control.HIDIOCGRAWINFO,control.HIDIOCGRAWUNIQ256):
            def ioctl(fd,command,data,mutate):
                if command==failing:raise OSError(errno.ENODEV,'gone')
                return identity_ioctl(fd,command,data,mutate)
            with self.subTest(command=failing),patch.object(control.os,"open",return_value=123), \
                 patch.object(control.os,"fstat",return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), \
                 patch.object(control.fcntl,"ioctl",side_effect=ioctl),patch.object(control.os,"close") as close:
                with self.assertRaises(control.HidDisconnected):
                    with control.LinuxHid("/dev/hidraw123") as hid:hid.serial_bytes()
                close.assert_called_once_with(123)

    def test_truncated_missing_or_nonascii_serial_rejected(self):
        for payload,length in ((b"",0),(b"X",1),(b"not-terminated",14),(b"\xff\0",2),(b"a\0b\0",4)):
            def ioctl(fd,command,data,mutate):
                if command==control.HIDIOCGRAWINFO:return identity_ioctl(fd,command,data,mutate)
                data[:len(payload)]=payload
                return length
            with patch.object(control.os,"open",return_value=123), \
                 patch.object(control.os,"fstat",return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), \
                 patch.object(control.fcntl,"ioctl",side_effect=ioctl),patch.object(control.os,"close"):
                with control.LinuxHid("/dev/hidraw123") as hid:
                    with self.assertRaises(ValueError):hid.serial_bytes()

    def test_auto_selection_requires_one_matching_device(self):
        from sranipal_linux.eye_discovery import EyeHidCandidate
        first = EyeHidCandidate('/dev/hidraw123', '1-2')
        second = EyeHidCandidate('/dev/hidraw124', '1-3')
        with patch('sranipal_linux.eye_discovery.discover_eye_status_hid', return_value=[first]):
            self.assertEqual(control.select_node("auto"),"/dev/hidraw123")
        for nodes in ([],[first,second]):
            with patch('sranipal_linux.eye_discovery.discover_eye_status_hid', return_value=nodes), patch(
                    'sranipal_linux.eye_discovery.discover_eye_hid', return_value=nodes):
                with self.assertRaises(ValueError):control.select_node("auto")

    def test_auto_diagnostic_verifies_opened_device_before_feature_write(self):
        from sranipal_linux.eye_discovery import EyeHidCandidate
        candidate = EyeHidCandidate('/dev/hidraw123', '1-2.3')
        for failed_check in ('require_usb_port', 'require_status_usage'):
            with self.subTest(failed_check=failed_check), tempfile.TemporaryDirectory() as tmp, patch(
                    'sranipal_linux.eye_discovery.discover_eye_status_hid', return_value=[candidate]), patch.object(
                    control, 'eye_usb_present', return_value=False), patch.object(control, 'LinuxHid') as opened:
                hid = opened.return_value.__enter__.return_value
                getattr(hid, failed_check).side_effect = ValueError('replaced device')
                output = Path(tmp)/'trial.json'
                self.assertEqual(control.main(['--request-status', '--output', str(output)]), 1)
                self.assertEqual(json.loads(output.read_text())['stop_reason'], 'transport_error')
                opened.assert_called_once_with(candidate.node, writable=True)
                hid.require_usb_port.assert_called_once_with(candidate.usb_topology)
                hid.send_feature.assert_not_called()
                hid.read.assert_not_called()
                opened.return_value.__exit__.assert_called_once()

    def test_sysfs_selection_filters_identity_without_collecting_serials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for index,identity in ((1,"0003:00000BB4:00000309"),(2,"0003:00000BB4:0000030B")):
                device=root/f"hidraw{index}"/"device";device.mkdir(parents=True)
                (device/"uevent").write_text("HID_ID="+identity+"\nHID_UNIQ=NOT-LOGGED\n")
            self.assertEqual(control.control_nodes(root),["/dev/hidraw1"])

if __name__ == "__main__":
    unittest.main()
