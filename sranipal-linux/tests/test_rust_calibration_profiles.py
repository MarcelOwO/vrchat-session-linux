"""Exercise cross-backend saved calibration through the platform service and compiled SDK."""
import ctypes as C
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.eye_service_cli import _load_restore_profile, parser
from sranipal_linux.frames import EyeData, EyeDataV2
from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
from sranipal_linux.rust_library import default_library
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import envelope, event_wearable, inner
from test_eye_session import blob, tracker_property, uint
from test_native_launch_calibration import SimulatedCalibrationTracker
from test_windows_calibration_profile import profile


SDK = Path(os.environ.get('SRANIPAL_TEST_LIBRARY', Path(__file__).resolve().parents[1] / 'build/native/libSRanipal.so'))
SAVED = b'profile seven\0\xff'
IMPORTED = b'original-format opaque profile\0\xfe'


def last_request(tracker):
    return decode_service_message(tracker.transport.writes[-1][8:], backend='python')


def deliver(tracker, packet):
    tracker.transport.reads.append(envelope(packet))
    return tracker.step()


def notify(tracker, profile_id):
    deliver(tracker, inner(0x4e, 0, 3220, uint(profile_id)))


def publish_profile(check, local):
    tracker = SimulatedCalibrationTracker(check)
    with tracker.service:
        tracker.start()
        tracker.service.enable_calibration_api()
        notify(tracker, 6)
        stale = last_request(tracker)
        check.assertEqual(stale.opcode, 1100)
        # A new ID supersedes the read that is still in flight.
        deliver(tracker, inner(0x4e, 0, 3220, uint(7)) + inner(0x52, stale.message_id, 1100, blob(b'obsolete')))
        check.assertFalse(local.path.exists())
        check.assertGreater(last_request(tracker).message_id, stale.message_id)
        tracker.respond(1100, blob(SAVED))
        check.assertEqual(CalibrationArchive.load_bound(local.path), CalibrationArchive('serial', SAVED, 7))
        check.assertEqual(local.path.stat().st_mode & 0o777, 0o600)
        tracker.stop()
    return tracker.transport.writes


@enrolled_eye_sdk
def sdk_stop_restore(check, tracker, root, sdk):
    source = root / 'calibration.setpm'
    source.write_bytes(profile(42, IMPORTED, b'\x01nonempty metadata'))
    args = parser().parse_args(['--device', 'auto', '--channel', 'auto', '--info-method', 'read',
                                '--response-profile', 'platform-service', '--clock-method', 'ctrl1',
                                '--sync-interval', '5', '--calibration-api', '--calibration-restore-file',
                                str(source), '--calibration-restore-serial', 'serial'])
    imported = _load_restore_profile(args)
    check.assertEqual(imported.archive, CalibrationArchive('serial', IMPORTED))
    tracker.service.enable_calibration_api(restore_profile=imported)
    results = []
    sdk.EyeCalibration_GetLastCommandError.restype = C.c_uint8
    for status, expected in ((0, 0), (0x20000508, 1026)):
        handle, error = C.c_int32(), C.c_int32(-1)
        check.assertEqual(sdk.EyeCalibration_Initial(C.byref(handle)), 0)
        check.assertEqual(sdk.EyeCalibration_SendCommand(handle, 8, None, 0), 0)
        tracker.step()
        tracker.respond(1010)
        check.assertEqual(sdk.EyeCalibration_GetLastCommandError(handle, C.byref(error)), 1)
        check.assertEqual(error.value, 0)
        check.assertEqual(sdk.EyeCalibration_SendCommand(handle, 12, None, 0), 0)
        tracker.step()
        tracker.respond(1020)
        check.assertEqual(sdk.EyeCalibration_GetLastCommandError(handle, C.byref(error)), 0)
        check.assertEqual(last_request(tracker).payload, blob(IMPORTED))
        tracker.respond(1110, status=status)
        check.assertEqual(sdk.EyeCalibration_GetLastCommandError(handle, C.byref(error)), 1)
        check.assertEqual(error.value, expected)
        results.append(error.value)
        check.assertEqual(sdk.EyeCalibration_Release(handle), 0)
    return results


@enrolled_eye_sdk
def reconnect(check, path):
    tracker = SimulatedCalibrationTracker(check, startup_calibration='saved-profile')
    with tracker.service, ExitStack() as stack:
        tracker.start_metadata()
        notify(tracker, 3)
        tracker.respond(1490, tracker_property(8, b'false'))
        check.assertEqual(last_request(tracker).payload, blob(SAVED))
        check.assertFalse((path / 'eye.frame').exists())
        tracker.respond(1110)
        tracker.respond(1220)
        check.assertEqual(tracker.session.startup_calibration_outcome, 'applied')
        frame, = deliver(tracker, inner(0x53, 0, 0x505, event_wearable(71)))
        check.assertEqual(frame.frame_sequence, 71)
        sdk = C.CDLL(str(SDK))
        sdk_outputs = []
        for kind, getter, data in ((0, sdk.GetEyeData, EyeData()), (2, sdk.GetEyeData_v2, EyeDataV2())):
            check.assertEqual(sdk.Initial(kind, None), 0)
            stack.callback(sdk.Release, kind)
            check.assertEqual(getter(C.byref(data)), 0)
            check.assertEqual(data.frame_sequence, 71)
            sdk_outputs.append(hashlib.sha256(bytes(data)).hexdigest())
        errors = sdk_stop_restore(check, tracker, path, sdk)
        tracker.stop()
    return tracker.transport.writes, sdk_outputs, errors


def compare(check, writer, reader):
    with tempfile.TemporaryDirectory(prefix='srl-profile-') as directory, ExitStack() as stack:
        path = Path(directory)
        stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=directory, XDG_RUNTIME_DIR=directory,
                                       SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_HID_NODE='frame',
                                       SRANIPAL_LINUX_EYE_ENABLED='1'))
        local = LocalCalibrationProfile.for_device('serial')
        observed = {}
        if 'rust' in (reader, writer):
            from sranipal_linux import rust_calibration_profile as native
            for name in ('load_archive', 'save_archive', 'load_windows', 'restore_blob', 'startup_profile_action'):
                observed[name] = stack.enter_context(patch.object(native, name, wraps=getattr(native, name)))

        with patch.dict(os.environ, SRANIPAL_LINUX_WIRE=writer):
            first = publish_profile(check, local)
        if writer == 'rust':
            check.assertEqual(observed['save_archive'].call_count, 1)
            check.assertIsNotNone(observed['save_archive'].call_args.kwargs['owner'])
        if observed:
            for observer in observed.values():
                observer.reset_mock()
        saved = local.path.read_bytes()
        with patch.dict(os.environ, SRANIPAL_LINUX_WIRE=reader):
            second, frames, sdk_errors = reconnect(check, path)
        if reader == 'rust':
            for name in ('load_archive', 'startup_profile_action', 'restore_blob'):
                check.assertTrue(observed[name].called, name)
                check.assertTrue(all(call.kwargs['owner'] is not None for call in observed[name].call_args_list))
            check.assertEqual(observed['load_windows'].call_count, 1)
        check.assertEqual(local.path.read_bytes(), saved)
        requests = [decode_service_message(wire[8:], backend='python').opcode for wire in second]
        check.assertEqual(requests, [1000, 1600, 1420, 1330, 1490, 1110, 1220] + [1010, 1020, 1110] * 2 + [1230])
        return dict(saved_archive_sha256=hashlib.sha256(saved).hexdigest(),
                    writer_usb_sha256=hashlib.sha256(b''.join(first)).hexdigest(),
                    reader_usb_sha256=hashlib.sha256(b''.join(second)).hexdigest(),
                    first_sdk_gaze_sequence=71, sdk_frame_sha256=frames, sdk_stop_results=sdk_errors,
                    reader_requests=requests)


@unittest.skipUnless(SDK.is_file() and default_library().is_file(), 'Build the Rust library and C SDK')
class ProfileParityTests(unittest.TestCase):
    def test_switching_backends_preserves_profiles_and_sdk_restore_results(self):
        self.compare_pairs()

    def compare_pairs(self):
        ref = compare(self, 'python', 'python')
        for writer, reader in (('python', 'rust'), ('rust', 'python'), ('rust', 'rust')):
            with self.subTest(writer=writer, reader=reader):
                self.assertEqual(compare(self, writer, reader), ref)
        return ref


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        result = ProfileParityTests().compare_pairs()
        print(json.dumps(dict(scope='Simulated platform USB and compiled SDK with private disk archives',
                              hardware_tested=False, matching_writer_reader_pairs=4, **result), indent=2))
    else:
        unittest.main()
