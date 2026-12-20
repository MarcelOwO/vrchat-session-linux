"""Launch the five-target fitting and calibration presenter against the native device owner."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.calibration_client import CalibrationClient
from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.openvr_ipd import DEFAULT_IPD_METERS
from sranipal_linux.tobii_commands import (
    calibration_point, calibration_point_from_htc, lens_configuration, lens_vectors_from_ipd,
)
import test_native_launch_calibration as launch_fixture
from test_standalone_sdk_clients import SDK
from test_standalone_usb_calibration import captured, native_tracker
from test_rust_eye_acquisition import fixture_binary


@enrolled_eye_sdk
def launch(root, *, cancel=False, presenter_env=None, timeout=25):
    env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
    env.update(HOME=str(root), XDG_RUNTIME_DIR=str(root), XDG_STATE_HOME=str(root / 'state'),
               SRANIPAL_LINUX_FRAME_DIR=str(root / 'frames'), SRANIPAL_LINUX_EYE_ENABLED='1',
               PATH=str(root) + os.pathsep + os.environ['PATH'], TEST_CANCEL_FIT='1' if cancel else '0')
    env.update(presenter_env or {})
    child = subprocess.run([sys.executable, __file__, '--client'], stdin=subprocess.DEVNULL, env=env,
                           capture_output=True, text=True, timeout=timeout)
    if child.returncode:
        raise AssertionError(f'SDK launcher failed ({child.returncode}): {child.stderr}')
    *diagnostics, status = child.stdout.splitlines()
    return int(status), '\n'.join([*diagnostics, child.stderr])


def presenter_run(check, scenario):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        frames = root / 'frames'
        launch_fixture.CalibrationLaunchTests.write_presenter(root, use_producer_frames=True)
        history = root / 'state' / 'sranipal-linux' / 'calibration-history.ini'
        archive = root / 'profiles' / (hashlib.sha256(b'unit').hexdigest() + '.json')
        with native_tracker(root, 'presenter-' + scenario):
            sample = read_live_frame('eye', directory=frames)
            check.assertIsNotNone(sample)
            for eye in (sample.data.verbose.left, sample.data.verbose.right):
                check.assertEqual(eye.validity & 17, 17)
                check.assertEqual((eye.pupil_position.x, eye.pupil_position.y), (.5, .5))
            code, log = launch(root, cancel=scenario == 'cancel-fit')
            check.assertEqual(code, SCENARIOS[scenario], log)
            check.assertEqual(history.exists(), scenario == 'success', log)
            if scenario.endswith('already-inactive'):
                check.assertIn('Tracker confirmed calibration inactive. Released handle', log)
            if scenario == 'cancel-fit':
                check.assertFalse(list(root.glob('request-*.bin')))
            # The presenter releases its exclusive handle on success and definitive failure.
            owner = CalibrationClient(directory=frames)
            handle = owner.initial()
            owner.release(handle)
        writes = captured(root)
        operations = [w.opcode for w in writes]
        expected_ops = []
        if scenario != 'cancel-fit':
            expected_ops = [1470, 1010, 1060] + [1031] * 5
            if scenario not in ('first-rejected', 'last-rejected', 'cancel-already-inactive'):
                expected_ops.append(1070)
            expected_ops.append(1020)
            if scenario == 'success':
                expected_ops.append(1100)
        check.assertEqual(operations, expected_ops + [1230], log)
        check.assertEqual([w.message_id for w in writes], list(range(8, 8 + len(writes))))
        if scenario != 'cancel-fit':
            vectors = lens_vectors_from_ipd(DEFAULT_IPD_METERS, backend='python')
            check.assertEqual(writes[0].payload, lens_configuration(1, *vectors, backend='python').payload)
            for command, target in zip(writes[3:8], WINDOWS_FIVE_TARGETS, strict=True):
                coordinates = calibration_point_from_htc(target, backend='python')
                check.assertEqual(command.payload, calibration_point(1, coordinates, backend='python').payload)
        if scenario == 'success':
            stored = CalibrationArchive.load(archive, device_identity='unit')
            check.assertEqual((stored.profile_id, stored.blob), (45, b'native tracker calibration'))
        else:
            check.assertFalse(archive.exists())
        device = json.loads((root / 'device-result.json').read_text())
        check.assertTrue(device['shutdown_acknowledged'])
        check.assertFalse(device['calibration_session_unresolved'])
        return {'scenario': scenario, 'sdk_status': code, 'saved_history': history.exists(),
                'new_handle_acquired': handle > 0, 'saved_profile': archive.exists(),
                'usb_opcodes': operations, 'shutdown_acknowledged': device['shutdown_acknowledged'],
                'usb_request_sha256': hashlib.sha256(b''.join(w.encode(backend='python') for w in writes)).hexdigest()}


SCENARIOS = {'cancel-fit': 2002, 'first-rejected': 0, 'last-rejected': 1026,
             'rejected-compute': 1026, 'failed-compute': -2, 'success': 0,
             'stop-already-inactive': 1026, 'cancel-already-inactive': 1}


@unittest.skipUnless(SDK.is_file() and shutil.which('cargo'), 'Build the Linux SDK and native test fixture')
class NativePresenterTests(unittest.TestCase):
    def test_launcher_fitting_targets_and_results(self):
        for case in SCENARIOS:
            with self.subTest(case=case):
                presenter_run(self, case)


if __name__ == '__main__':
    if sys.argv[1:] == ['--client']:
        # Keep the full signed SDK return value across the child process boundary.
        sdk_launch = ctypes.CDLL(str(SDK)).LaunchEyeCalibration
        sdk_launch.argtypes = [ctypes.c_void_p]
        sdk_launch.restype = ctypes.c_int32
        print(sdk_launch(None), flush=True)
    elif sys.argv[1:] == ['--report']:
        print(json.dumps({'scope': 'Compiled Linux SDK, bundled presenter, fake OpenVR display and native eye owner on simulated USB',
                          'hardware_tested': False, 'fixture_sha256': hashlib.sha256(fixture_binary().read_bytes()).hexdigest(),
                          'runs': [presenter_run(unittest.TestCase(), mode) for mode in SCENARIOS]}, indent=2))
    else:
        unittest.main()
