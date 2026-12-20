"""Real signal delivery through a synthetic USB service and acknowledged stop."""
from contextlib import redirect_stderr
import io
import os
import signal
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux import eye_service_cli
from sranipal_linux.eye_service import EyeService, EyeServiceState
from sranipal_linux.eye_session import EyeSession, SessionState
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import FakeTransport, envelope, inner, event_wearable
from test_eye_session import uint, unit, tracker_property


class InterruptTests(unittest.TestCase):
    def run_service(self, *, interrupt_at='publish', require_fresh=False, read_error=False,
                    unsubscribe_status=0, interrupt_shutdown=False, signum=signal.SIGINT):
        transport = None
        service = None
        publications = []

        class Transport(FakeTransport):
            def __init__(self, node):
                nonlocal transport
                super().__init__()
                transport = self
                self.sent_event = False
                self.unsubscribe_acks = 0

            def query_device_info(self, deadline):
                return {}

            def write(self, data, deadline):
                super().write(data, deadline)
                request = decode_service_message(data[8:])
                bodies = {1000: uint(65544), 1600: uint(0) * 3,
                          1420: unit(), 1330: tracker_property()}
                if request.opcode == 1230 and interrupt_shutdown:
                    signal.raise_signal(signum)
                status = unsubscribe_status if request.opcode == 1230 else 0
                self.reads.append(envelope(inner(0x52, request.message_id, request.opcode,
                                                  bodies.get(request.opcode, b''), status=status)))
                return len(data)

            def read(self, deadline):
                if self.reads:
                    packet = super().read(deadline)
                    if service.state == EyeServiceState.STOPPING:
                        self.unsubscribe_acks += 1
                    return packet
                if not self.sent_event:
                    self.sent_event = True
                    if interrupt_at == 'read':
                        signal.raise_signal(signum)
                    if read_error:
                        raise OSError('synthetic USB read failure')
                    return envelope(inner(0x53, 0, 0x505, event_wearable(41)))
                raise AssertionError('Service continued polling after requested stop')

        def publish(frame):
            publications.append(frame.frame_sequence)
            if interrupt_at == 'publish':
                signal.raise_signal(signum)

        def service_factory(session, **options):
            nonlocal service
            service = EyeService(session, publisher=publish, **options)
            return service

        def run(args):
            return original_run(args, transport_factory=Transport, service_factory=service_factory,
                                clock=lambda: 10., clock_ns=lambda: 10_000_000_000)

        original_run = eye_service_cli.run
        arguments = ['--device', '/synthetic/eye-usb', '--channel', '0', '--info-method', 'query',
                     '--response-profile', 'platform-service', '--clock-method', 'ctrl1',
                     '--association', 'wearable-only', '--startup-calibration', 'off', '--sync-interval', '2']
        if require_fresh:
            arguments.append('--require-fresh-output')
        original_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        errors = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,
                SRANIPAL_LINUX_FRAME_DIR=directory), patch.object(eye_service_cli, 'run', side_effect=run), redirect_stderr(errors):
            code = eye_service_cli.main(arguments)
        for sig, original in original_handlers.items():
            self.assertIs(signal.getsignal(sig), original)
        self.assertTrue(transport.closed)
        return code, transport, service, publications, errors.getvalue()

    def test_sigint_inside_bulk_read_or_publication_finishes_acknowledged_shutdown(self):
        for phase in ('read', 'publish'):
            with self.subTest(phase=phase):
                code, transport, service, publications, errors = self.run_service(interrupt_at=phase)
                self.assertEqual(code, 0, errors)
                self.assertEqual(publications, [41])
                self.assertEqual(transport.unsubscribe_acks, 1)
                self.assertIn(('close', 0), transport.calls)
                self.assertEqual(service.state, EyeServiceState.CLOSED)
                self.assertEqual(service.session.state, SessionState.CLOSED)
                self.assertNotIn('Eye service failed', errors)

    def test_sigterm_completes_acknowledged_shutdown_before_close(self):
        code, transport, service, publications, errors = self.run_service(signum=signal.SIGTERM)
        self.assertEqual(code, 0, errors)
        self.assertEqual(publications, [41])
        self.assertEqual(transport.unsubscribe_acks, 1)
        self.assertEqual(service.state, EyeServiceState.CLOSED)

    def test_sigterm_during_long_reconnect_wait_stops_before_rescan(self):
        from sranipal_linux.eye_discovery import EyeDeviceNotFound
        waits = []
        original_run = eye_service_cli.run

        def sleep(delay):
            waits.append(delay)
            signal.raise_signal(signal.SIGTERM)

        def simulate(args):
            return original_run(args, clock=lambda:0., sleep=sleep)

        args = ['--device','auto','--device-sysfs','1-2','--unit-serial','unit-1',
                '--reconnect','--reconnect-interval','90','--channel','0','--info-method','query',
                '--response-profile','platform-service','--clock-method','ctrl1','--sync-interval','2']
        for fresh, expected in [(False, 0), (True, 2)]:
            waits.clear()
            with self.subTest(fresh=fresh), patch.object(eye_service_cli, 'run', side_effect=simulate), patch.object(
                    eye_service_cli, '_run_once', side_effect=EyeDeviceNotFound('simulated removal')) as start:
                self.assertEqual(eye_service_cli.main(args + (['--require-fresh-output'] if fresh else [])), expected)
                self.assertEqual(start.call_count, 1)
                self.assertEqual(waits, [.1])

    def test_second_sigint_during_unsubscribe_does_not_abort_acknowledgment(self):
        code, transport, _, _, errors = self.run_service(interrupt_shutdown=True)
        self.assertEqual(code, 0, errors)
        self.assertEqual(transport.unsubscribe_acks, 1)
        self.assertIn(('close', 0), transport.calls)

    def test_interrupted_required_capture_still_reports_incomplete(self):
        code, transport, _, _, errors = self.run_service(require_fresh=True)
        self.assertEqual(code, 2)
        self.assertEqual(transport.unsubscribe_acks, 1)
        self.assertIn('Eye trial interrupted', errors)

    def test_pending_interrupt_does_not_hide_a_real_read_failure(self):
        code, transport, _, _, errors = self.run_service(interrupt_at='read', read_error=True)
        self.assertEqual(code, 1)
        self.assertEqual(transport.unsubscribe_acks, 0)
        self.assertIn('synthetic USB read failure', errors)

    def test_unsubscribe_rejection_remains_a_failure(self):
        code, transport, _, _, errors = self.run_service(unsubscribe_status=0x20000001)
        self.assertEqual(code, 1)
        self.assertEqual(transport.unsubscribe_acks, 1)
        self.assertIn('Eye service failed', errors)
        self.assertNotIn(('close', 0), transport.calls)


if __name__ == '__main__':
    unittest.main()
