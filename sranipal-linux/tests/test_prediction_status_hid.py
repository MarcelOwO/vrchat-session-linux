import errno
import itertools
import unittest
from unittest.mock import Mock, call, patch

from sranipal_linux.eye_hid import build_status_request, build_tracking_status
from sranipal_linux.eye_service_cli import run
from sranipal_linux.prediction_status_hid import PredictionStatusHid
from test_eye_service_cli import Link, Service, Session, Transport


class PredictionStatusHidTests(unittest.TestCase):
    def setUp(self):
        self.sender = PredictionStatusHid('/dev/hidraw5', '1-2.3', b'unit-A')
        self.device = Mock()
        self.device.serial_bytes.return_value = b'unit-A'
        factory = patch('sranipal_linux.prediction_status_hid.LinuxHid', return_value=self.device)
        self.opened = factory.start()
        self.addCleanup(factory.stop)
        self.report = build_tracking_status(1)

    def test_checks_opened_device_and_uses_a_new_handle_each_time(self):
        with self.assertRaises(ValueError):
            self.sender(build_status_request())
        self.opened.assert_not_called()
        for value in (False, True):
            report = build_tracking_status(int(value))
            self.assertEqual(self.sender(report), 0)
            self.assertEqual(self.device.method_calls, [
                call.require_usb_port('1-2.3'), call.require_tracking_status_report(),
                call.serial_bytes(), call.send_feature(report), call.close()])
            self.device.reset_mock()
        self.assertEqual(self.opened.call_count, 2)
        self.assertEqual(self.sender.snapshot()['reports_sent'], 2)

    def test_failed_selection_never_writes_and_can_be_retried(self):
        self.opened.side_effect = PermissionError(errno.EACCES, 'denied')
        self.assertEqual(self.sender(self.report), 1)
        self.opened.side_effect = None
        self.device.require_tracking_status_report.side_effect = ValueError('wrong layout')
        self.assertEqual(self.sender(self.report), 1)
        self.device.require_tracking_status_report.side_effect = None
        self.device.serial_bytes.return_value = b'unit-B'
        self.assertEqual(self.sender(self.report), 1)
        self.device.send_feature.assert_not_called()
        self.assertEqual(self.device.close.call_count, 2)
        self.assertEqual(self.sender.selection_failures, 3)
        self.device.serial_bytes.return_value = b'unit-A'
        self.assertEqual(self.sender(self.report), 0)

    def test_failed_feature_ioctl_and_close_record_actual_outcomes(self):
        self.device.send_feature.side_effect = OSError(errno.EIO, 'short transfer')
        self.device.close.side_effect = OSError(errno.EINTR, 'close error')
        self.assertEqual(self.sender(self.report), 0)
        self.assertEqual(self.sender.snapshot(), dict(attempts=1, reports_sent=0, selection_failures=0,
            transfer_errors=1, close_errors=1, last_outcome='transfer_unconfirmed'))
        self.device.send_feature.assert_called_once_with(self.report)

    def test_standalone_launcher_only_configures_explicit_predictor_status(self):
        from sranipal_linux.eye_status import PredictorStatusState
        from test_eye_service_cli import CliTests
        args = CliTests().args()
        args.prediction_status = True
        with self.assertRaisesRegex(ValueError, '--prediction-status requires'):
            run(args)
        args.hid_node = '/dev/hidraw5'
        runtime = Mock()
        def factory(*values, **options):
            service = Service(*values, **options)
            service.runtime = runtime
            return service
        ticks = itertools.count()
        worker = Mock()
        with patch('sranipal_linux.hid_control.LinuxHid', return_value=self.device), patch(
                'sranipal_linux.hid_keepalive.HidKeepaliveWorker', return_value=worker):
            self.assertEqual(run(args, transport_factory=Transport, session_factory=Session, link_factory=Link,
                                 pipeline_factory=object, service_factory=factory, clock=lambda:next(ticks)*.05), 0)
        self.opened.assert_not_called()  # Only processing a predictor sample may open the sender.
        sender, = runtime.configure_tracking_status.call_args.args
        options = runtime.configure_tracking_status.call_args.kwargs
        self.assertIsNone(options['active_modules'])
        self.assertIsInstance(options['state'], PredictorStatusState)
        self.assertEqual(sender(self.report), 0)
        self.device.send_feature.assert_called_once_with(self.report)
        worker.stop.assert_called_once()
