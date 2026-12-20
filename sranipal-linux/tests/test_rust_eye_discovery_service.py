"""Run the eye service and SDK against a renumbering simulated USB device."""
import ctypes as C
import errno
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux import eye_discovery as discovery
from sranipal_linux.eye_discovery_backend import eye_discovery_backend
from sranipal_linux.eye_service_cli import parser, run
from sranipal_linux.eye_session import EyeSessionError
from sranipal_linux.frames import EyeDataV2
from sranipal_linux.tobii_protocol import decode_service_message
from sranipal_linux.usb_transport import EyeUsbDisconnected
from test_eye_service_integration import FakeTransport, envelope, inner, event_wearable
from test_eye_session import tracker_property, uint, unit


def usb(root, name, number):
    location = root / 'devices' / name
    location.mkdir(parents=True)
    for attr, value in [('idVendor','2104'), ('idProduct','020f'), ('busnum','1'), ('devnum',str(number))]:
        (location / attr).write_text(value)
    entry = root / 'bus/usb/devices' / name
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.symlink_to(location, target_is_directory=True)
    return entry


def scenario(check, backend, replacement, library, probe=None):
    with tempfile.TemporaryDirectory(prefix='srl-eye-reconnect-') as tmp:
        root = Path(tmp)
        frames = root / 'frames'
        sysfs = root / 'sys'
        original = usb(sysfs, '1-2.4', 7)
        snapshots, opened, sessions, sdk_frames, missing_statuses = [], [], [], [], []
        stop = False
        now = 10.
        inserted = False
        sdk = C.CDLL(library)
        sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
        sdk.GetEyeData_v2.argtypes = [C.POINTER(EyeDataV2)]
        sdk.Release.argtypes = [C.c_int32]
        initialized = False
        discover = discovery.discover_eye_usb

        def scan():
            # Only inject the sysfs root. The selected backend performs the real
            # enumeration, hub/exact matching and missing/ambiguity decisions.
            result = discover(sysfs)
            check.assertEqual(eye_discovery_backend(), backend)
            snapshots.append([candidate.sysfs_name for candidate in result])
            return result

        class Transport(FakeTransport):
            def __init__(self, node):
                super().__init__()
                opened.append(node)
                sessions.append(self)
                self.first = len(opened) == 1
                self.sent_gaze = False
                self.unsubscribed = False

            def query_device_info(self, deadline):
                return {}

            def write(self, data, deadline):
                request = decode_service_message(data[8:])
                identity = unit()
                if not self.first and replacement:
                    identity = identity.replace(b'serial', b'other!')
                bodies = {1000:uint(65544), 1600:uint(0)*3, 1420:identity, 1330:tracker_property()}
                self.reads.append(envelope(inner(0x52, request.message_id, request.opcode,
                                                 bodies.get(request.opcode, b''))))
                self.unsubscribed |= request.opcode == 1230
                return len(data)

            def read(self, deadline):
                nonlocal initialized, stop
                if self.reads:
                    return super().read(deadline)
                if probe is not None and not self.sent_gaze:
                    event = probe.next_event(frames, self.first)
                    if event is not None:
                        return envelope(event.encode())
                if not self.sent_gaze:
                    self.sent_gaze = True
                    return envelope(inner(0x53, 0, 0x505, event_wearable(41 if self.first else 73)))
                if not initialized:
                    check.assertEqual(sdk.Initial(2, None), 0)
                    initialized = True
                frame = EyeDataV2()
                check.assertEqual(sdk.GetEyeData_v2(C.byref(frame)), 0)
                sdk_frames.append(frame.frame_sequence)
                if not self.first:
                    stop = True
                    return None
                original.unlink()
                shutil.rmtree(sysfs/'devices'/original.name)
                # This other tracker is visible and shares the original hub.
                usb(sysfs, '1-2.5', 10)
                raise EyeUsbDisconnected(errno.ENODEV, 'synthetic device removed')

        def wait(seconds):
            nonlocal now, inserted
            check.assertTrue(initialized)
            check.assertFalse((frames/'eye.frame').exists())
            status = sdk.GetEyeData_v2(C.byref(EyeDataV2()))
            missing_statuses.append(status)
            check.assertEqual(status, 13)
            if probe is not None:
                probe.disconnected(frames)
            now += seconds
            if len(snapshots) == 2 and not inserted:
                usb(sysfs, '1-2.4', 19)
                inserted = True

        args = parser().parse_args([
            '--device', 'auto', '--headset-hub', '1-2', '--reconnect-after-streaming',
            '--reconnect-attempts', '3', '--reconnect-interval', '.01', '--channel', '0',
            '--info-method', 'query', '--response-profile', 'platform-service',
            '--clock-method', 'ctrl1', '--sync-interval', '2', '--association', 'wearable-only',
        ])
        args._stop_requested = lambda: stop
        with patch.dict(os.environ, SRANIPAL_LINUX_EYE_DISCOVERY=backend,
                        SRANIPAL_LINUX_FRAME_DIR=str(frames), SRANIPAL_LINUX_HID_NODE='frame'), patch.object(
                discovery, 'discover_eye_usb', side_effect=scan):
            try:
                options = dict(transport_factory=Transport, clock=lambda:now,
                               clock_ns=lambda:int(now * 1e9), sleep=wait)
                if replacement:
                    with check.assertRaisesRegex(EyeSessionError, 'serial does not match'):
                        run(args, **options)
                else:
                    check.assertEqual(run(args, **options), 0)
                check.assertTrue(initialized)
                check.assertEqual(sdk.GetEyeData_v2(C.byref(EyeDataV2())), 13)
            finally:
                if initialized:
                    check.assertEqual(sdk.Release(2), 0)
        check.assertEqual(opened, ['/dev/bus/usb/001/007', '/dev/bus/usb/001/019'])
        check.assertEqual(snapshots, [['1-2.4'], ['1-2.5'], ['1-2.4', '1-2.5']])
        check.assertEqual(sdk_frames, [41] if replacement else [41, 73])
        check.assertEqual(missing_statuses, [13, 13])
        check.assertEqual(sessions[-1].unsubscribed, not replacement)
        check.assertTrue(all(s.closed for s in sessions))
        return dict(usb_snapshots=snapshots, opened_nodes=opened, sdk_sequences=sdk_frames,
                    sdk_during_disconnect=missing_statuses, same_sdk_registration=True,
                    replacement_serial_rejected=replacement, all_transports_closed=True)


def verify(library):
    check = unittest.TestCase()
    result = {}
    for name, replaced in [('original_returns', False), ('different_serial_at_original_port', True)]:
        reference = scenario(check, 'python', replaced, library)
        result[name] = scenario(check, 'rust', replaced, library)
        check.assertEqual(reference, result[name])
    return result


class EyeDiscoveryServiceTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'select the native SDK test library')
    def test_registered_sdk_client_across_reenumeration_and_replacement(self):
        verify(os.environ['SRANIPAL_TEST_LIBRARY'])


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['--report']:
        print(json.dumps(dict(scope='Temporary sysfs, simulated USB reads, real eye service and C SDK',
                              hardware_tested=False, trials=verify(os.environ['SRANIPAL_TEST_LIBRARY'])), indent=2))
    else:
        unittest.main()
