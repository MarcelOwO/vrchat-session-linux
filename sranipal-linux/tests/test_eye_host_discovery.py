"""Exercise the combined launcher's initial USB wait without opening a device."""
from contextlib import ExitStack, redirect_stderr
import fcntl
import io
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.eye_discovery import EyeDeviceNotFound, EyeUsbCandidate, HidDeviceNotFound
from sranipal_linux.eye_service_cli import parser, run
from sranipal_linux.usb_transport import EyeUsbNodePermissionDenied
from test_runtime_global_modules import WireClient


class FirstEyeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.args = parser().parse_args([
            '--runtime-ports', '0', '0', '--serve-before-eye', '--reconnect-after-streaming',
            '--device', 'auto', '--device-wait', '.25', '--association', 'wearable-only',
            '--info-method', 'query', '--response-profile', 'platform-service',
            '--channel', 'auto', '--clock-method', 'auto', '--sync-interval', '2'])
        self.scope = ExitStack()
        self.addCleanup(self.scope.close)
        directory = Path(self.scope.enter_context(tempfile.TemporaryDirectory()))
        self.scope.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(directory),
                                            SRANIPAL_LINUX_USER_CONFIG=str(directory/'settings.ini')))
        self.scope.enter_context(redirect_stderr(io.StringIO()))
        self.ports = directory/'eye.ports'
        self.now = 0.

    def sleep(self, delay):
        self.now += delay
        self.assertLess(self.now, 3., 'first discovery failed to honor stop or deadline')

    def start(self, discover, transport=None):
        with patch('sranipal_linux.eye_discovery.discover_eye_usb', side_effect=discover):
            return run(self.args, transport_factory=transport, clock=lambda: self.now, sleep=self.sleep)

    def test_wait_serves_registered_client_until_cancelled(self):
        records = []
        def absent():
            record = self.ports.read_bytes()
            if not records:
                magic, master, _ = struct.unpack('<8sHH', record)
                self.assertEqual(magic, b'SRPORT01')
                self.client = WireClient(master, 4720)
                self.scope.callback(self.client.close)
                self.assertEqual(self.client.register(), 0)
            self.assertEqual(self.client.create(11)[0], 1023)
            records.append(record)
            return []
        self.args._stop_requested = lambda: self.now >= 1.
        self.assertEqual(self.start(absent), 0)
        self.assertGreater(len(records), 4)
        self.assertEqual(len(set(records)), 1)
        # Discovery treats an unlocked record as retired.
        with self.ports.open('rb') as port_file:
            fcntl.flock(port_file, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def test_explicit_trial_deadline_still_bounds_absence(self):
        self.args.duration = .75
        with self.assertRaises(EyeDeviceNotFound):
            self.start(lambda: [])
        self.assertAlmostEqual(self.now, .75)

    def test_preselected_identity_waits_without_spending_reconnect_attempts(self):
        self.args.reconnect_after_streaming = False
        self.args.reconnect = True
        self.args.device_sysfs = '1-2.4'
        self.args.unit_serial = 'expected-headset'
        self.args.reconnect_attempts = 1
        self.args.reconnect_interval = .05
        self.args._stop_requested = lambda: self.now >= 1.5
        wrong_port = EyeUsbCandidate('1-2.5', '/dev/bus/usb/001/009', '1-2.5')
        self.assertEqual(self.start(lambda: [wrong_port], lambda _: self.fail('Opened other headset')), 0)
        self.assertGreaterEqual(self.now, 1.5)

    def test_scoped_hid_waits_for_selected_interface_and_cancels(self):
        serial_file = self.ports.parent/'serial'
        serial_file.write_text('expected-headset\n')
        self.args.hid_node = 'auto'
        self.args.hid_sysfs = '1-2.4'
        self.args.hid_serial_file = str(serial_file)
        self.args._stop_requested = lambda: self.now >= 1.
        with patch('sranipal_linux.eye_discovery.select_status_hid', side_effect=HidDeviceNotFound) as select:
            self.assertEqual(self.start(lambda: self.fail('Opened USB before the scoped HID appeared')), 0)
        self.assertGreater(select.call_count, 4)
        self.assertTrue(all(call.kwargs['usb_topology'] == self.args.hid_sysfs for call in select.call_args_list))

    def test_permission_denied_after_late_enumeration_is_bounded(self):
        candidate = EyeUsbCandidate('1-2.4', '/dev/bus/usb/001/008', '1-2.4')
        attempts = []
        def open_node(node):
            attempts.append(self.now)
            raise EyeUsbNodePermissionDenied('node is inaccessible')
        with self.assertRaises(EyeUsbNodePermissionDenied):
            self.start(lambda: [candidate] if self.now >= 1. else [], open_node)
        self.assertGreaterEqual(attempts[0], 1.)
        self.assertAlmostEqual(attempts[-1] - attempts[0], self.args.device_wait)
