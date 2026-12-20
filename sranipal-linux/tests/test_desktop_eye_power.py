import errno
import struct
import threading
import time
import unittest
from contextlib import contextmanager, ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sranipal_linux.desktop_eye_power import DesktopEyePower, open_status_hid
from sranipal_linux.eye_discovery import EyeHidCandidate
from sranipal_linux.eye_service import EyeServiceState
from sranipal_linux.eye_hid import build_keepalive, build_status_request
from sranipal_linux.hid_control import HidDisconnected, LinuxHid, HIDIOCGFEATURE64
from sranipal_linux.runtime_host import RuntimeHost


def report(code, index):
    return b'\x03\xd0\x2c' + bytes(58) + bytes([code]) + struct.pack('<H', index)


class Fixture:
    def __init__(self, final=(0, 1)):
        self.info = bytearray(64)
        struct.pack_into('<I', self.info, 12, 0xae123a55)
        self.info[22] = 7
        self.probe, self.challenge, self.reply, self.final = Mock(), Mock(), Mock(), Mock()
        self.probe.read_eye_info.return_value = bytes(self.info)
        self.challenge.read.side_effect = [b'unrelated'] + [report(1, i) for i in range(10)]
        self.final.read.side_effect = [b'unrelated'] + [report(code, i) for i, code in enumerate(final)]
        self.phases = iter((self.probe, self.challenge, self.reply, self.final))
        self.opened, self.closed = [], []
        self.clock = time.monotonic

    @contextmanager
    def open(self, port, serial):
        assert port == '1-2' and serial == b'test'
        handle = next(self.phases)
        self.opened.append(handle)
        try:
            yield handle
        finally:
            self.closed.append(handle)

    def owner(self):
        return DesktopEyePower('1-2', b'test', opener=self.open, clock=self.clock)


class DesktopPowerTests(unittest.TestCase):
    def test_reference_sequence_status_codes_info_and_lifetime(self):
        for final, result in [((0, 1), 0), ((3,), 1), ((0,) * 10, 4)]:
            with self.subTest(final=final):
                f = Fixture(final)
                w = f.owner()
                self.assertEqual(w.signal(lambda: False), result)
                snap = w.status_snapshot()
                self.assertEqual(f.opened, [f.probe, f.challenge, f.reply, f.final])
                self.assertEqual(f.opened, f.closed)
                f.challenge.send_feature.assert_called_once_with(build_status_request())
                f.reply.send_feature.assert_called_once_with(build_keepalive(b'test', report(1, 9)))
                f.final.send_feature.assert_called_once_with(build_status_request())
                self.assertEqual((snap['valid_status_reports'], snap['ignored_reports']), (10 + len(final), 2))
                self.assertEqual((snap['status_requests_sent'], snap['keepalive_responses_sent']), (2, 1))
                self.assertEqual((snap['power_exchanges'], snap['last_power_result']), (1, result))
                self.assertEqual(snap['power_results_by_phase']['periodic'],
                                 dict(attempts=1, successes=int(result == 0), last_result=result))
                self.assertEqual((snap['info_version'], snap['info_byte_22']), (123, 7))

    def test_failed_info_ioctl_and_failed_open_take_different_paths(self):
        f = Fixture()
        f.probe.read_eye_info.side_effect = OSError(errno.EIO, 'unsupported')
        w = f.owner()
        self.assertEqual(w.signal(lambda: False), 0)
        self.assertEqual(w.status_snapshot()['info_version'], 0)
        self.assertEqual(w.status_snapshot()['info_byte_22'], 0)
        for startup in (False, True):
            opener = Mock(side_effect=HidDisconnected(errno.ENODEV, 'gone'))
            w = DesktopEyePower('1-2', b'test', opener=opener)
            if startup:
                with self.assertRaises(HidDisconnected):
                    w.signal(lambda: False, phase='startup')
            else:
                self.assertEqual(w.signal(lambda: False), 2)
            opener.assert_called_once()
            snapshot = w.status_snapshot()
            self.assertEqual((snapshot['last_power_result'], snapshot['info_version'], snapshot['info_latched']),
                             (2, -1, False))

    def test_failed_later_probe_preserves_last_identification(self):
        f = Fixture()
        opener = Mock(side_effect=[f.open('1-2', b'test') for _ in range(4)] + [OSError('unplugged')])
        w = DesktopEyePower('1-2', b'test', opener=opener)
        self.assertEqual(w.signal(lambda: False), 0)
        self.assertEqual(w.signal(lambda: False), 2)
        snapshot = w.status_snapshot()
        self.assertEqual((snapshot['info_version'], snapshot['info_latched']), (123, True))
        self.assertEqual(snapshot['power_results_by_phase']['periodic'],
                         dict(attempts=2, successes=1, last_result=2))

    def test_timeout_and_shutdown_release_unanswered_read_without_followup(self):
        for cancel in (False, True):
            f = Fixture()
            elapsed = [0.]
            f.clock = lambda: elapsed[0]
            def no_input(deadline):
                elapsed[0] = deadline
            f.challenge.read.side_effect = no_input
            w = f.owner()
            self.assertEqual(w.signal(lambda: cancel and elapsed[0] >= .2), None if cancel else 2)
            self.assertAlmostEqual(elapsed[0], .2 if cancel else 10.)
            self.assertEqual(f.opened, [f.probe, f.challenge])
            self.assertEqual(f.closed, f.opened)
            f.challenge.send_feature.assert_called_once_with(build_status_request())
            w.close()
            self.assertIsNone(w.signal(lambda: False))

    def test_every_open_checks_new_descriptor_physical_port_and_serial(self):
        selected = EyeHidCandidate('/dev/hidraw7', '1-2')
        with patch('sranipal_linux.desktop_eye_power.discover_eye_status_hid', return_value=(selected,)), \
                patch('sranipal_linux.desktop_eye_power.LinuxHid') as factory:
            hid = factory.return_value.__enter__.return_value
            hid.serial_bytes.side_effect = [b'test', b'other']
            with open_status_hid('1-2', b'test') as opened:
                self.assertIs(opened, hid)
            with self.assertRaisesRegex(ValueError, 'serial changed'), open_status_hid('1-2', b'test'):
                self.fail('accepted different headset')
            self.assertEqual(factory.return_value.__exit__.call_count, 2)
            self.assertEqual(hid.require_status_usage.call_count, 2)
            self.assertEqual([c.args for c in hid.require_usb_port.call_args_list], [('1-2',)] * 2)
            hid.send_feature.assert_not_called()

    def test_linux_info_ioctl_has_fixed_seed_and_requires_complete_report(self):
        hid = object.__new__(LinuxHid)
        hid.fd = 15
        def feature(fd, command, buffer, mutate):
            self.assertEqual((fd, command, mutate), (15, HIDIOCGFEATURE64, True))
            self.assertEqual(bytes(buffer), bytes.fromhex('04 87 29') + bytes(61))
            buffer[22] = 5
            return 64
        with patch('fcntl.ioctl', side_effect=feature):
            self.assertEqual(hid.read_eye_info()[22], 5)
        with patch('fcntl.ioctl', return_value=3), self.assertRaises(OSError):
            hid.read_eye_info()

    def test_desktop_monitor_waits_after_completion_and_cancels_on_close(self):
        setting = SimpleNamespace(enabled=1)
        entered, returned, second = (threading.Event() for _ in range(3))
        times = []
        def signal(cancelled):
            times.append(time.monotonic())
            if len(times) == 1:
                entered.set()
                returned.wait(2)
                times.append(time.monotonic())
            else:
                second.set()
                while not cancelled():
                    time.sleep(.002)
        service = SimpleNamespace(state=EyeServiceState.STREAMING,
                                  desktop_eye_power=SimpleNamespace(signal=signal))
        host = RuntimeHost(service, desktop_eye_settings=SimpleNamespace(read=lambda: setting))
        with patch('sranipal_linux.runtime_host._DESKTOP_EYE_POLL_SECONDS', .03), ExitStack() as stack:
            host._start_desktop_eye_monitor(stack)
            self.assertTrue(entered.wait(1))
            setting.enabled = 0
            returned.set()
            self.assertFalse(second.wait(.1))
            setting.enabled = 1
            self.assertTrue(second.wait(1))
        self.assertGreaterEqual(times[2] - times[1], .03)

    def test_desktop_monitor_only_signals_current_streaming_service(self):
        polled, entered, retired = (threading.Event() for _ in range(3))
        def read():
            polled.set()
            return SimpleNamespace(enabled=1)
        def signal(cancelled):
            entered.set()
            while not cancelled():
                time.sleep(.002)
            retired.set()

        service = SimpleNamespace(state=EyeServiceState.STARTING,
                                  desktop_eye_power=SimpleNamespace(signal=signal))
        host = RuntimeHost(service, desktop_eye_settings=SimpleNamespace(read=read))
        with patch('sranipal_linux.runtime_host._DESKTOP_EYE_POLL_SECONDS', .01), ExitStack() as stack:
            host._start_desktop_eye_monitor(stack)
            polled.clear()
            self.assertTrue(polled.wait(1))
            self.assertFalse(entered.is_set())
            service.state = EyeServiceState.STREAMING
            self.assertTrue(entered.wait(1))
            service.state = EyeServiceState.CLOSED
            self.assertTrue(retired.wait(1))
