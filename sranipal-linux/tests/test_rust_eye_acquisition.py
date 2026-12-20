"""Read the native producer through the compiled SDK using a synthetic usbfs kernel."""
from contextlib import contextmanager, ExitStack
import ctypes as C
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.eye_measurements import verbose_from_wearable
from sranipal_linux.frames import EyeData, EyeDataV2
from sranipal_linux.tobii_wearable import decode_wearable_payload
from test_rust_eye_replay import ROOT, gaze
from test_rust_wearable_startup import LIBRARY

FIXTURE = 'eye_stream::driver::tests::usb::acquisition::published_frames_for_external_reader'


@lru_cache(maxsize=1)
def fixture_binary():
    profile = os.environ.get('SRANIPAL_TEST_ACQUISITION_PROFILE', 'dev')
    if profile not in ('dev', 'release'):
        raise ValueError('Unknown acquisition test profile')
    build = subprocess.run(['cargo', 'test', '--manifest-path', str(ROOT/'rust/Cargo.toml'), '--locked', '--offline', '--profile', profile,
                            '-p', 'sranipal-runtime', '--lib', '--no-run', '--message-format=json'],
                           cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if build.returncode:
        raise RuntimeError(f'Could not build the synthetic USB fixture: {build.stderr}\n{build.stdout[-4000:]}')
    for line in build.stdout.splitlines():
        record = json.loads(line)
        if record.get('target', {}).get('name') == 'sranipal_runtime' and record.get('executable'):
            return Path(record['executable'])
    raise RuntimeError('Cargo did not return the runtime test binary')


@contextmanager
def acquired_eye_frames(root, samples, *, legacy=False, fixture=FIXTURE, source=gaze):
    """Yield an iterator that holds each native eye.frame until the caller advances."""
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    samples = list(samples)
    sequences = [seq for seq, _ in samples]
    if not sequences or len(set(sequences)) != len(sequences):
        raise ValueError('The fixture needs one or more distinct sequences')
    (root/'sequences.json').write_text(json.dumps(sequences))
    if legacy:
        (root/'legacy').touch()
    for i, (seq, signed_x) in enumerate(samples):
        (root/f'{i}.usb').write_bytes(source(seq, 0, x_fixed=signed_x)[0].encode())
    env = dict(os.environ, SRANIPAL_TEST_ACQUISITION_EXCHANGE=str(root))
    log = root/'producer.log'
    with log.open('wb') as output, subprocess.Popen([fixture_binary(), '--ignored', '--exact', fixture],
             cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT) as producer:
        def frames():
            for i, seq in enumerate(sequences):
                until = time.monotonic() + 12
                while not (root/f'ready-{i}').exists():
                    if producer.poll() is not None:
                        raise AssertionError(log.read_text())
                    if time.monotonic() >= until:
                        raise TimeoutError(f'Native producer did not publish frame {seq}')
                    time.sleep(.002)
                yield seq
                (root/f'consumed-{i}').touch()

        try:
            yield frames()
        finally:
            # A failed or partial consumer must release every subsequent frame.
            for i in range(len(sequences)):
                (root/f'consumed-{i}').touch()
            try:
                code = producer.wait(timeout=10)
            except subprocess.TimeoutExpired:
                producer.kill()
                producer.wait()
                raise
        if code or not (root/'result.json').is_file():
            raise AssertionError(log.read_text())


@enrolled_eye_sdk
def sdk_trial(check, legacy):
    samples = [(41, -32768), (42, 8192), (43, 49152)]
    with tempfile.TemporaryDirectory(prefix='srl-acquired-sdk-') as tmp, ExitStack() as stack:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        profile = os.environ.get('SRANIPAL_TEST_ACQUISITION_PROFILE', 'dev')
        env.update(XDG_RUNTIME_DIR=tmp, XDG_STATE_HOME=tmp, SRANIPAL_LINUX_FRAME_DIR=str(root/'frames'),
                   SRANIPAL_TEST_ACQUISITION_PROFILE=profile,
                   SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_WIRE='python')
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        sdk = C.CDLL(str(LIBRARY))
        getters = ((0, sdk.GetEyeData, EyeData), (2, sdk.GetEyeData_v2, EyeDataV2))
        readouts = []
        with acquired_eye_frames(root, samples, legacy=legacy) as sequences:
            for index, seq in enumerate(sequences):
                packet = gaze(seq, 0, x_fixed=samples[index][1])[0]
                reference = verbose_from_wearable(decode_wearable_payload(packet.payload)).verbose
                for kind, getter, data_type in getters:
                    if index == 0:
                        check.assertEqual(sdk.Initial(kind, None), 0)
                        stack.callback(sdk.Release, kind)
                    data = data_type()
                    check.assertEqual(getter(C.byref(data)), 0)
                    check.assertEqual(data.frame_sequence, seq)
                    for side in ('left', 'right'):
                        eye = getattr(data.verbose, side)
                        check.assertTrue(eye.validity & 2)
                        check.assertEqual(bytes(eye.direction), bytes(getattr(reference, side).direction))
                readouts.append(dict(sequence=seq, left_x=data.verbose.left.direction.x,
                                     right_x=data.verbose.right.direction.x))
        check.assertFalse((root/'frames'/'eye.frame').exists())
        for _, getter, data_type in getters:
            check.assertEqual(getter(C.byref(data_type())), 13)
        report = json.loads((root/'result.json').read_text())
        check.assertTrue(report['shutdown_acknowledged'])
        check.assertFalse(report['subscription_unconfirmed'])
        return dict(clock=report['clock_method'], producer=report, usbfs=json.loads((root/'usbfs.json').read_text()),
                    acquired_gaze=readouts,
                    sdk_status_after_close=[13, 13])


@unittest.skipUnless(LIBRARY.is_file() and shutil.which('cargo'), 'Build the Linux SDK and install Cargo')
class AcquisitionSdkTests(unittest.TestCase):
    def test_both_clock_methods_reach_the_sdk_from_a_discovered_device(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                sdk_trial(self, legacy)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(dict(scope='Synthetic sysfs and usbfs, native wearable producer, both compiled eye SDK getters',
                              hardware_tested=False,
                              cargo_profile=os.environ.get('SRANIPAL_TEST_ACQUISITION_PROFILE', 'dev'),
                              producer_fixture_sha256=hashlib.sha256(fixture_binary().read_bytes()).hexdigest(),
                              sdk_sha256=hashlib.sha256(LIBRARY.read_bytes()).hexdigest(),
                              runs=[sdk_trial(unittest.TestCase(), m) for m in (False, True)]),
                         indent=2))
    else:
        unittest.main()
