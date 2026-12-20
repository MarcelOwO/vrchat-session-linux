"""Exercise the desktop power opt-in from the launcher through eye-service recovery."""
import errno
import unittest
from unittest.mock import Mock, patch

import test_start_tracking
from test_eye_service_cli import Link, Service, Session, Transport
from sranipal_linux.eye_discovery import EyeDeviceNotFound, EyeHidCandidate, EyeUsbCandidate
from sranipal_linux.eye_service import EyeServiceState
from sranipal_linux.eye_service_cli import parser, run
from sranipal_linux.usb_transport import EyeUsbDisconnected


class DesktopEyePowerCliTests(unittest.TestCase):
    def setUp(self):
        # Capture the actual command line. The launcher fixture mocks both
        # child processes and the service fixtures below replace all device I/O.
        launcher = test_start_tracking.StartTrackingTests()
        children = [Mock(), Mock()]
        for child in children:
            child.poll.return_value = None
            child.wait.return_value = 0
        self.assertEqual(launcher.run_launcher(children, arguments=('--desktop-eye-power',)), 0)
        eye, face = [call.args[0] for call in launcher.launch_calls]
        self.assertNotIn('--desktop-eye-power', face)
        self.args = parser().parse_args(eye[3:])
        self.assertTrue(self.args.desktop_eye_power and self.args.reconnect_after_streaming)
        self.assertTrue(self.args.diagnostics)
        self.args.device_wait = 30.
        self.args.reconnect_interval = .25
        self.args.reconnect_attempts = 1
        self.now = 0.
        self.events = []

        def fake(name, **kwargs):
            replacement = patch(name, **kwargs)
            mocked = replacement.start()
            self.addCleanup(replacement.stop)
            return mocked

        self.first = EyeHidCandidate('/dev/hidraw7', '1-2.3')
        self.hids = fake('sranipal_linux.eye_discovery.discover_eye_status_hid', return_value=(self.first,))
        self.usbs = fake('sranipal_linux.eye_discovery.discover_eye_usb',
                         side_effect=lambda: self.scan_usb())
        self.usb = EyeUsbCandidate('1-2.4', '/dev/bus/usb/001/005', '1-2.4')
        self.open_hid = fake('sranipal_linux.hid_control.LinuxHid')
        self.open_hid.return_value.serial_bytes.return_value = b'headset-A'
        self.power = fake('sranipal_linux.desktop_eye_power.DesktopEyePower')
        self.owner = self.power.return_value
        self.results = iter(())
        self.owner.signal.side_effect = self.signal
        self.legacy = fake('sranipal_linux.hid_keepalive.HidKeepaliveWorker')
        self.host = fake('sranipal_linux.runtime_host.RuntimeHost').return_value
        self.host.start.return_value = self.host.ports = (1001, 1002)
        self.host.replace_service.side_effect = lambda service, **_: setattr(self.host, 'service', service)
        self.addCleanup(self.legacy.assert_not_called)

    def scan_usb(self):
        self.events.append(('scan', self.now))
        return (self.usb,)

    def signal(self, cancelled, *, phase):
        self.assertFalse(cancelled())
        self.events.append(('startup' if phase == 'startup' else 'find', self.now))
        return next(self.results)

    def sleep(self, seconds):
        self.now += seconds

    def run_service(self, transport, service=Service):
        return run(self.args, transport_factory=transport, link_factory=Link, session_factory=Session,
                   service_factory=service, clock=lambda: self.now, sleep=self.sleep)

    def test_startup_error_stops_before_discovery(self):
        from io import StringIO
        import json
        from sranipal_linux.eye_trial_progress import EyeTrialProgress

        log = StringIO()
        self.args._trial_progress = EyeTrialProgress(log)
        def snapshot():
            self.owner.close.assert_called_once_with()
            return dict(last_power_result=4, power_exchanges=1)
        self.owner.status_snapshot.side_effect = snapshot
        self.results = iter([4])
        with self.assertRaisesRegex(RuntimeError, 'startup returned status 4'):
            self.run_service(lambda _: self.fail('unexpected USB open'))
        self.assertEqual(self.events, [('startup', 0.)])
        self.assertEqual(json.loads(log.getvalue().splitlines()[-1])['hid']['last_power_result'], 4)
        self.owner.close.assert_called_once_with()
        self.host.start.assert_called_once()
        self.host.replace_service.assert_not_called()
        self.host.close.assert_called_once_with()

    def test_five_failed_discovery_power_calls_wait_two_seconds_after_each(self):
        self.results = iter([0, 4, 1, 2, 4, 1])
        with self.assertRaises(EyeDeviceNotFound):
            self.run_service(lambda _: self.fail('unexpected USB open'))
        self.assertEqual(self.events, [('startup', 0.), ('find', 0.), ('find', 2.), ('find', 4.),
                                       ('find', 6.), ('find', 8.)])
        self.assertEqual(self.now, 10.)
        self.owner.close.assert_called_once_with()

    def test_verified_startup_find_and_rebound_after_streaming(self):
        self.results = iter([0, 4, 0, 0, 0])
        second = EyeHidCandidate('/dev/hidraw12', self.first.usb_topology)
        other = EyeHidCandidate('/dev/hidraw15', '1-2.7')
        self.hids.side_effect = [(self.first,), (other, second)]
        hids = [Mock(), Mock()]
        for hid in hids:
            hid.serial_bytes.return_value = b'headset-A'
        self.open_hid.side_effect = hids
        stream_serials = []
        transports = []
        case = self

        def open_usb(node):
            case.events.append(('open', case.now))
            transport = Transport(node)
            transports.append(transport)
            return transport

        class SimulatedService(Service):
            def enable_diagnostics(self):
                case.assertIs(self.hid_keepalive, self.desktop_eye_power)

            def enable_calibration_api(self, **options):
                self.calibration_control = Mock()
                self.calibration_control.retire_on_disconnect.return_value = False

            def step(self, deadline):
                if self.state == EyeServiceState.STARTING:
                    stream_serials.append(self.session.options.get('expected_unit_serial'))
                    self.session.unit_info = {'serial': 'eye-A'}
                elif self.state == EyeServiceState.STREAMING:
                    if len(stream_serials) == 1:
                        case.usb = EyeUsbCandidate('1-2.4', '/dev/bus/usb/001/012', '1-2.4')
                        raise EyeUsbDisconnected(errno.ENODEV, 'simulated disconnect')
                    raise KeyboardInterrupt
                super().step(deadline)

        self.assertEqual(self.run_service(open_usb, SimulatedService), 0)
        self.assertEqual(self.events, [
            ('startup', 0.), ('find', 0.), ('find', 2.), ('scan', 2.), ('open', 2.),
            ('startup', 2.25), ('find', 2.25), ('scan', 2.25), ('open', 2.25)])
        self.assertEqual([t.node for t in transports], ['/dev/bus/usb/001/005', '/dev/bus/usb/001/012'])
        self.assertTrue(all(t.closed for t in transports))
        self.assertEqual(stream_serials, [None, 'eye-A'])
        self.assertEqual([call.args[0] for call in self.open_hid.call_args_list], [self.first.node, second.node])
        for hid in hids:
            hid.require_usb_port.assert_called_once_with(self.first.usb_topology)
            hid.require_status_usage.assert_called_once_with()
            hid.serial_bytes.assert_called_once_with()
        self.assertEqual([call.args for call in self.power.call_args_list], [('1-2.3', b'headset-A')]*2)
        self.assertEqual(self.owner.close.call_count, 2)
        self.host.start.assert_called_once()
        attachments = self.host.replace_service.call_args_list
        self.assertEqual([call.args[0].session.link.transport for call in attachments], transports)
        self.assertEqual([call.kwargs for call in attachments], [dict(preparing=True)] * 2)
        self.host.close.assert_called_once_with()
