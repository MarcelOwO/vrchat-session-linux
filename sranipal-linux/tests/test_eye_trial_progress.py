import os
from pathlib import Path
import sys
import threading
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.eye_service_cli import main, run
from sranipal_linux.eye_trial_progress import read_trial_report, REPORT_NAME, TRIAL_ENV
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import FakeTransport, envelope, inner
from test_headset_test import runner


class EyeTrialProgressTests(unittest.TestCase):
    def test_image_subscription_rejection_keeps_acknowledged_gaze_and_denied_stream(self):
        from test_eye_session import blob, tracker_property, uint, unit

        class HeadsetReplies(FakeTransport):
            def read_device_info(self, deadline):
                return {}

            def read(self, deadline):
                request = decode_service_message(self.writes[-1][8:])
                feature = 77 if request.opcode == 1900 and request.payload.startswith(uint(77)) else 1001
                bodies = {1000:uint(65544), 1600:uint(1)+uint(77)+uint(0),
                          1420:unit(), 1330:tracker_property(), 1490:b'',
                          1900:uint(feature)+uint(0)+blob(b'test'), 1910:b'', 1911:b'', 1220:b'', 1915:b''}
                denied = request.opcode == 1220 and request.payload.startswith(uint(0x50b))
                return envelope(inner(0x52, request.message_id, request.opcode, bodies[request.opcode],
                                      status=0x20000505 if denied else 0))

        transport = HeadsetReplies()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                TRIAL_ENV:'1', 'SRANIPAL_LINUX_FRAME_DIR':directory}), patch(
                'sranipal_linux.eye_service_cli.run', side_effect=lambda args: run(
                    args, transport_factory=lambda _:transport, pipeline_factory=object)):
            code = main(['--device','/dev/bus/usb/001/002','--channel','0','--clock-method','ctrl1',
                         '--response-profile','platform-service','--info-method','read','--sync-interval','2',
                         '--subscription-fields','service-empty','--duration','1'])
            report = read_trial_report(directory)
        self.assertEqual(code, 1)
        self.assertEqual(len(transport.writes), 12)
        self.assertTrue(transport.closed)
        self.assertEqual(report['protocol_version'], 65544)
        self.assertEqual(report['ppu_state'], {'enabled':1, 'feature_id':77, 'access_state':0})
        self.assertTrue(report['ppu_authorized'])
        self.assertEqual(report['rejection'], {
            'operation':'subscribing', 'opcode':1220, 'request_id':11, 'stream':0x50b,
            'wire_status':536872197, 'wire_status_hex':'0x20000505',
            'status_name':'TTP_PARSER_ERROR_PROTOCOL_UNAUTHORIZED', 'accepted_streams':[0x505]})

    def test_malformed_negotiation_reports_pending_request_without_sockets(self):
        class MalformedReply(FakeTransport):
            def read_device_info(self, deadline):
                return {}

            def read(self, deadline):
                request = decode_service_message(self.writes[-1][8:])
                return envelope(inner(0x52, request.message_id, request.opcode, b'\x07\0\0\0\0'))

        transport = MalformedReply()
        with tempfile.TemporaryDirectory() as directory:
            env = {TRIAL_ENV: '1', 'SRANIPAL_LINUX_FRAME_DIR': directory}
            with patch.dict(os.environ, env), patch('sranipal_linux.eye_service_cli.run',
                    side_effect=lambda args: run(args, transport_factory=lambda _: transport,
                                                  pipeline_factory=object)):
                code = main(['--device', '/dev/bus/usb/001/002', '--channel', '0', '--clock-method', 'ctrl1',
                             '--info-method', 'read', '--response-profile', 'platform-service', '--sync-interval', '2'])
            self.assertEqual(code, 1)
            self.assertTrue(transport.closed)
            self.assertEqual(len(transport.writes), 1)
            self.assertRegex(read_trial_report(directory)['last_operation'], r'^negotiating, opcode 1000, request \d+$')

    def test_negotiated_version_survives_metadata_rejection_and_teardown(self):
        from test_eye_session import uint, unit
        class UnsupportedMetadata(FakeTransport):
            def read_device_info(self, deadline):
                return {}
            def read(self, deadline):
                request = decode_service_message(self.writes[-1][8:])
                bodies = {1000: uint(65543), 1600:uint(0)+uint(0)+uint(0), 1420: unit(), 1330: b''}
                return envelope(inner(0x52, request.message_id, request.opcode, bodies[request.opcode],
                                      status=7 if request.opcode == 1330 else 0))
        transport = UnsupportedMetadata()
        with tempfile.TemporaryDirectory() as directory:
            env = {TRIAL_ENV:'1', 'SRANIPAL_LINUX_FRAME_DIR':directory}
            with patch.dict(os.environ, env), patch('sranipal_linux.eye_service_cli.run',
                    side_effect=lambda args: run(args, transport_factory=lambda _:transport, pipeline_factory=object)):
                code = main(['--device','/dev/bus/usb/001/002','--channel','0','--clock-method','ctrl1',
                             '--response-profile','platform-service','--info-method','read','--sync-interval','2'])
            self.assertEqual(code, 1)
            result = read_trial_report(directory)
            self.assertEqual(result['protocol_version'],65543)
            self.assertIn('tracker_properties, opcode 1330', result['last_operation'])
            self.assertEqual(len(transport.writes), 4)
            self.assertTrue(transport.closed)

    def test_early_enumeration_failure_retains_actual_worker_counts(self):
        # Use the real keepalive loop with reports from a simulated HID.
        sent = threading.Event()

        class Hid:
            def __init__(self, *_args, **_opts):
                self.reports = [b'invalid', b'\x03\xd0\x2c' + bytes(58) + b'\x01\x55\xaa']

            def require_status_usage(self): pass
            def serial_bytes(self): return b'SERIAL_NOT_FOR_LOGGING'
            def close(self): pass

            def read(self, deadline):
                if self.reports:
                    return self.reports.pop(0)
                threading.Event().wait(.01)
                return None

            def send_feature(self, report):
                if report[10] == 8:
                    sent.set()

        time = [1.]
        def wait(delay):
            self.assertTrue(sent.wait(1.))
            time[0] += delay

        with tempfile.TemporaryDirectory() as directory:
            env = {TRIAL_ENV: '1', 'SRANIPAL_LINUX_FRAME_DIR': directory}
            with patch.dict(os.environ, env), patch('sranipal_linux.hid_control.LinuxHid', Hid), patch(
                    'sranipal_linux.eye_discovery.discover_eye_usb', return_value=()), patch(
                    'sranipal_linux.eye_service_cli.run', side_effect=lambda args: run(
                        args, pipeline_factory=object, clock=lambda: time[0], sleep=wait)):
                code = main(['--device', 'auto', '--device-wait', '.1', '--hid-node', '/dev/hidraw-test',
                             '--hid-request-status', '--channel', '0', '--clock-method', 'ctrl1', '--info-method',
                             'read', '--response-profile', 'platform-service', '--sync-interval', '2'])
            self.assertEqual(code, 1)
            self.assertEqual(read_trial_report(directory), {
                'last_operation': 'wait_for_eye_usb',
                'hid': {'valid_status_reports': 1, 'ignored_reports': 1, 'status_requests_sent': 1,
                        'keepalive_responses_sent': 1, 'status_codes': {'1': 1}}})
            self.assertNotIn(b'SERIAL_NOT_FOR_LOGGING', (Path(directory) / REPORT_NAME).read_bytes())

    def test_acquisition_failure_returns_early_report_through_trial_subprocess(self):
        producer = """
import errno
from unittest.mock import patch
from sranipal_linux.eye_service_cli import main,run
class Missing:
    def __init__(self,node):
        raise PermissionError(errno.EACCES,'synthetic claim failure')
with patch('sranipal_linux.eye_service_cli.run',side_effect=lambda args: run(
        args, transport_factory=Missing, pipeline_factory=object)):
    code=main(['--device','/dev/bus/usb/001/002','--channel','0','--info-method','query',
        '--response-profile','platform-service','--clock-method','ctrl1','--sync-interval','2'])
raise SystemExit(code)
"""
        with patch.object(runner, 'read_status', side_effect=FileNotFoundError):
            result = runner.capture('eye', [sys.executable, '-c', producer])
        self.assertEqual(result['startup'], {'last_operation': 'claim_eye_usb'})
        self.assertEqual(result['service_exit'], 1)
        self.assertFalse(result['capture_passed'])

    def test_timed_out_trial_preserves_last_startup_progress(self):
        import signal
        from unittest.mock import MagicMock

        process = MagicMock()
        process.poll.return_value = None
        process.returncode = -signal.SIGINT
        def fake_launch(*args, env, **kwargs):
            root = Path(env['SRANIPAL_LINUX_FRAME_DIR'])
            (root / REPORT_NAME).write_text('{"last_operation":"open_platform_channel"}\n')
            context = MagicMock()
            context.__enter__.return_value = process
            return context

        with patch.object(runner.subprocess, 'Popen', side_effect=fake_launch), patch.object(
                runner.time, 'monotonic', side_effect=(0., 31.)):
            result = runner.capture('eye', ['simulated-service'])
        process.send_signal.assert_called_once_with(signal.SIGINT)
        process.wait.assert_called_once_with(timeout=5)
        self.assertTrue(result['trial_deadline_exceeded'])
        self.assertFalse(result['capture_passed'])
        self.assertEqual(result['startup']['last_operation'], 'open_platform_channel')

    def test_partial_final_record_keeps_last_complete_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / REPORT_NAME).write_bytes(b'{"last_operation":"wait_for_eye_usb"}\n{"hid":')
            self.assertEqual(read_trial_report(directory), {'last_operation': 'wait_for_eye_usb'})
