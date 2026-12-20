"""Drive the public SDK, OpenXR presenter and native eye owner on simulated devices."""
from bisect import bisect_right
import hashlib
import json
import math
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from sranipal_linux.calibration_client import CalibrationClient
from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.tobii_commands import (
    calibration_point, calibration_point_from_htc, lens_configuration, lens_vectors_from_ipd,
)
from test_standalone_launch_calibration import launch
from test_standalone_sdk_clients import ROOT, SDK
from test_standalone_usb_calibration import captured, native_tracker


@unittest.skipUnless(SDK.is_file() and shutil.which('cargo'), 'Build the native SDK and device fixture')
class OpenXRDeviceCalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        headers = ('openxr/openxr.h', 'EGL/egl.h', 'GL/gl.h')
        if not shutil.which('cc') or not all((Path('/usr/include') / h).is_file() for h in headers):
            raise unittest.SkipTest('OpenXR native development headers/compiler unavailable')
        build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(build.cleanup)
        cls.helper = Path(build.name) / 'overlay'
        subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                        ROOT / 'native/openxr_overlay.c', ROOT / 'tests/native_openxr_mock.c',
                        ROOT / 'tests/native_calibration_frames.c', '-Wl,--wrap=xrEndFrame',
                        '-lm', '-o', cls.helper], check=True)

    def run_presenter(self, root, *, stalled):
        # Use the production entry point even in source-only test environments.
        cli = root / 'sranipal-linux-calibrate-vr'
        installed = Path(sys.executable).parent / cli.name
        if installed.is_file():
            cli.symlink_to(installed)
        else:
            cli.write_text(f'#!{sys.executable}\nfrom sranipal_linux.calibration_vr_client import main\n'
                           'raise SystemExit(main())\n')
            cli.chmod(0o700)
        env = {'SRANIPAL_LINUX_CALIBRATION_BACKEND': 'openxr',
               'SRANIPAL_LINUX_OPENXR_HELPER': str(self.helper),
               'SRXR_TEST_LOG': str(root / 'renderer.log'), 'SRXR_TEST_FRAMES': str(root / 'frames.log')}
        if stalled:
            env.update(SRXR_TEST_STALL_HOLD='1', SRANIPAL_LINUX_CALIBRATION_ARGS=json.dumps([
                '--frame', 'headset', '--target-profile', 'windows-five', '--new-handle', '--automatic']))
        with native_tracker(root, 'presenter-stalled' if stalled else 'presenter-success'):
            status, log = launch(root, presenter_env=env, timeout=65)
            self.assertEqual(status, 1 if stalled else 0, log)
            client = CalibrationClient(directory=root / 'frames')
            client.release(client.initial())  # The SDK-owned handle was released.
        device = json.loads((root / 'device-result.json').read_text())
        self.assertTrue(device['shutdown_acknowledged'], log)
        self.assertFalse(device['calibration_session_unresolved'], log)
        self.assertIn('64.00 mm (OpenXR stereo views)', log)
        writes = captured(root)
        self.assertEqual([w.message_id for w in writes], list(range(8, 8 + len(writes))))
        ipd, = struct.unpack('f', struct.pack('f', .064))
        lenses = lens_vectors_from_ipd(ipd, backend='python')
        self.assertEqual(writes[0].payload, lens_configuration(1, *lenses, backend='python').payload)
        return writes, log

    def test_each_usb_point_matches_the_held_binocular_quad(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            writes, log = self.run_presenter(root, stalled=False)
            expected_ops = [1470, 1010, 1060] + [1031] * 5 + [1070, 1020, 1100, 1230]
            self.assertEqual([w.opcode for w in writes], expected_ops, log)
            frames = [line.split() for line in (root / 'frames.log').read_text().splitlines()]
            timestamps = [int(f[0]) for f in frames]
            geometry = [tuple(map(float, f[1:])) for f in frames]
            self.assertEqual(sorted(timestamps), timestamps)
            targets = json.loads((ROOT / 'tests/fixtures/calibration-targets.json').read_text())['points']
            scene = json.loads((ROOT / 'tests/fixtures/calibration-scene-hierarchy.json').read_text())
            for request, (x, y, z) in zip(writes[3:8], targets, strict=True):
                point = calibration_point_from_htc((x, y, z), backend='python')
                self.assertEqual(request.payload, calibration_point(1, point, backend='python').payload)
                expected = (x, y, -z, scene['focus_mesh']['base_diameter'])

                def matches(index):
                    return all(math.isclose(a, b, abs_tol=1e-8)
                               for a, b in zip(geometry[index], expected, strict=True))

                collected = int((root / f'collect-{request.message_id}.ns').read_text())
                frame = bisect_right(timestamps, collected) - 1
                self.assertGreaterEqual(frame, 0)
                self.assertTrue(matches(frame), (geometry[frame], expected))
                while frame > 0 and matches(frame - 1):
                    frame -= 1
                self.assertGreaterEqual((collected - timestamps[frame]) / 1e9, .495)
            self.assertTrue((root / 'state/sranipal-linux/calibration-history.ini').is_file())
            profile = root / 'profiles' / (hashlib.sha256(b'unit').hexdigest() + '.json')
            archive = CalibrationArchive.load(profile, device_identity='unit')
            self.assertEqual((archive.profile_id, archive.blob), (45, b'native tracker calibration'))

    def test_stalled_renderer_during_hold_cancels_before_usb_collect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            writes, log = self.run_presenter(root, stalled=True)
            self.assertIn('stalled', (root / 'frames.log').read_text())
            self.assertIn('Calibration stopped', log)
            self.assertEqual([w.opcode for w in writes], [1470, 1010, 1060, 1020, 1230], log)
            self.assertFalse((root / 'state/sranipal-linux/calibration-history.ini').exists())
            self.assertFalse(list((root / 'profiles').glob('*.json')))
