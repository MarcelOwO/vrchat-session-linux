"""Verify the managed eye consumer reads its registered host across prediction layout changes."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_postprocess import EyePostprocessor
from sranipal_linux.frames import EyeDataV2, publish
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.rust_library import default_library
from test_rust_facial_vrcft import APPLICATION, MODULE, TRIAL
from test_standalone_sdk_clients import SDK, ask, receive, stop_client


class Sensor:
    """Supply camera measurements and five inference scores to the real host modules."""
    def __init__(self, association):
        self.association = association
        self.state = SimpleNamespace(value='streaming')
        self.runtime = self

    def attach_hosted_eye(self, engine):
        self.engine = engine

    def feed(self, seq, raw=None):
        record = EyeDataV2(frame_sequence=seq, timestamp=seq*8)
        for side, eye in enumerate((record.verbose.left, record.verbose.right)):
            eye.validity = 15
            eye.direction.x = (-1 if side else 1) * (seq % 17) / 32
            eye.direction.y, eye.direction.z = .125 * (side+1), .75
            eye.pupil_diameter_mm = 3 + side + (seq % 7) / 8
            eye.openness = float((seq + side) % 2)
        mono_ns = time.monotonic_ns()
        self.engine.feed(HtcCallbackSample(seq, seq*8, bytes(record.verbose)), bytes([seq % 251])*20000
                         if raw is not None else None, raw, sequence=seq, timestamp_ms=seq*8,
                         gaze_time=mono_ns / 1e9, published_ns=mono_ns)
        return record


class EyeClient(TRIAL.ModuleEyeTrial):
    def __init__(self, module):
        super().__init__(module, APPLICATION)
        self.received = []

    def match_update(self, body):
        self.received.append(self.read_update(body)[0])

    def wait(self, condition, message):
        deadline = time.monotonic() + 6
        while not condition():
            self.poll()
            if time.monotonic() >= deadline:
                raise TimeoutError(f'{message}; recent unified eye values: {self.received[-2:]}')
            time.sleep(.002)

    def require(self, data, start):
        expected = self.sdk_values(data)
        self.wait(lambda: expected in self.received[start:], f'Expected unified eye sample {data.frame_sequence}: {expected}')
        return expected


def isolated_module(stack, module):
    sdk = Path(os.environ.get('SRANIPAL_TEST_LIBRARY', SDK)) if module is None else module.with_name('libSRanipal.so')
    module = MODULE if module is None else module
    root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    producer, client, package = (root / name for name in ('producer', 'client', 'module'))
    for directory in (producer, client, package):
        directory.mkdir(mode=0o700)
    shutil.copy2(module, package / module.name)
    shutil.copy2(sdk, package / 'libSRanipal.so')
    stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(producer)))
    return producer, client, package / module.name


def start_combined_host(stack, sensor, backend):
    host = RuntimeHost(sensor, announce=True, external_face=True, external_face_input=True,
                       registry_backend=backend, callback_backend=backend, output_backend=backend,
                       control_backend=backend, transport_backend=backend)
    host.start(0, 0)
    stack.callback(host.close)
    return host


def verify(module=None, *, backend='python'):
    check = unittest.TestCase()
    with ExitStack() as stack:
        producer, client, module = isolated_module(stack, module)
        sensor = Sensor('htc-buffer')
        host = start_combined_host(stack, sensor, backend)
        os.link(producer / 'eye.ports', client / 'eye.ports')
        trial = EyeClient(module)
        stack.callback(trial.close)
        trial.start(str(client))
        child = trial.child
        missing = (float(2**32),) * 8
        trial.wait(lambda: trial.updates >= 3, 'Initial eye updates')
        check.assertTrue(trial.initialized)
        check.assertTrue(all(values == missing for values in trial.received))
        # Inspect the preview capability and first pixel from the same package
        # through a second client. Unified tracking datagrams carry no pixels.
        peer = subprocess.Popen([sys.executable, '-c',
            'import sys; from pathlib import Path; import test_standalone_eye_mode_changes as p; '
            'p.SDK = Path(sys.argv[1]); p.sdk_reader(1)', str(module.with_name('libSRanipal.so'))],
            env=dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(client), SRANIPAL_LINUX_HID_NODE='frame',
                     PYTHONPATH=os.pathsep.join(filter(None, (str(Path(__file__).resolve().parent),
                                                            os.getenv('PYTHONPATH'))))),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        stack.callback(stop_client, peer)
        check.assertEqual(receive(peer), 'ready')
        check.assertEqual(ask(peer, 'init'), [0, 0])
        # This plausible, fresh SDK record is visible to the consumer only.
        trap = EyeDataV2(frame_sequence=999)
        for eye in (trap.verbose.left, trap.verbose.right):
            eye.validity, eye.direction.y, eye.pupil_diameter_mm, eye.openness = 14, -.875, 9.5, .99
        poison = trial.sdk_values(trap)
        poison_aux = bytes(trap.verbose) + struct.pack('<6f', 0., 0., .99, .99, 0., 0.) + bytes(20000)
        poison_aux += struct.pack('<30f', 0., 0., .99, .99, *([0.] * 26))
        publish(trap, directory=client, eye_aux=poison_aux)
        start = trial.updates
        # Give the managed acquisition worker time to perform another getter
        # while the stray file, whose freshness limit is 500 ms, still exists.
        hold_until = time.monotonic() + .2
        trial.wait(lambda: trial.updates >= start + 4 and time.monotonic() >= hold_until, 'Cold eye checks')
        check.assertFalse(poison in trial.received, 'VRCFT substituted eyes from its private frame file')

        reference = EyePostprocessor()
        fractional, gazes = set(), set()
        for seq in range(1, 55):
            left, right = ((.3, .575), (.62, .40), (.22, .75))[(seq-1)//18]
            raw = [.95, left, right, .3, .6]
            start = trial.updates
            data = sensor.feed(seq, raw)
            processed = reference.step(raw, left_origin_valid=True, right_origin_valid=True)
            data.verbose.left.openness, data.verbose.right.openness = processed[2:4]
            values = trial.require(data, start)
            for value in (values[3], values[7]):
                if 0 < value < 1:
                    fractional.add(value)
            gazes.add((values[0], values[4]))
        check.assertGreater(len(fractional), 2)
        check.assertGreater(len(gazes), 8)
        check.assertEqual(ask(peer, 'data')[4:], [0, seq, values[3], values[7], 1, 1, seq])

        sensor.state.value = 'closed'
        sensor = Sensor('wearable-only')
        host.replace_service(sensor)
        wearable_lids = set()
        for seq in range(55, 60):
            start = trial.updates
            data = sensor.feed(seq)
            values = trial.require(data, start)
            wearable_lids.add((values[3], values[7]))
        check.assertEqual(wearable_lids, {(0., 1.), (1., 0.)})
        check.assertEqual(ask(peer, 'data')[4:], [0, seq, values[3], values[7], 0, 0, 0])
        # End acquisition while the consumer still has a fresh unrelated file.
        sensor.state.value = 'closed'
        publish(trap, directory=client, eye_aux=poison_aux)
        start = trial.updates
        trial.wait(lambda: missing in trial.received[start:], 'Missing eyes after service loss')
        sensor = Sensor('wearable-only')
        host.replace_service(sensor)
        # A reattached service has no measurement yet. Its client must not
        # revive the previous sensor's still-recent publication.
        start = trial.updates
        wait_until = time.monotonic() + .10
        trial.wait(lambda: trial.updates >= start + 3 and time.monotonic() >= wait_until,
                   'Awaiting the replacement sensor')
        check.assertTrue(all(value == missing for value in trial.received[start:]))
        for seq in range(60, 63):
            start = trial.updates
            trial.require(sensor.feed(seq), start)
        check.assertFalse(poison in trial.received, 'VRCFT used the consumer-side file after source loss')
        check.assertIsNone(child.poll())
        check.assertIs(trial.child, child)
        check.assertFalse((producer / 'eye.frame').exists())
        check.assertEqual(ask(peer, 'close'), [0, 0])
        trial.close()
        check.assertTrue(trial.teardown)
        check.assertIsNone(trial.error)
        return dict(scope='Injected camera measurements and model outputs, real host postprocessing and VRCFT ModuleProcess.',
                    hardware_tested=False, same_module_process=True, host_backend=backend,
                    matched_camera_samples=54, distinct_binocular_x_pairs=len(gazes),
                    distinct_fractional_openness_values=len(fractional), matched_wearable_samples=5,
                    sdk_camera_preview_first_pixel=54, wearable_preview_and_expression_unavailable=True,
                    measured_openness_pairs=sorted(wearable_lids), missing_unified_data_after_source_loss=True,
                    recovered_wearable_samples=3,
                    producer_wrote_eye_frame=False, consumer_only_eye_values_rejected=True, teardown_acknowledged=True,
                    sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in (module, module.with_name('libSRanipal.so'), trial.executable)})


@unittest.skipUnless(all(p.is_file() for p in (MODULE, SDK, APPLICATION/'VRCFaceTracking.ModuleProcess')),
                     'Build the native SDK and VRCFT module and install VRCFaceTracking')
class HostedEyeModuleTests(unittest.TestCase):
    def test_isolated_module_reads_hosted_eye_source(self):
        verify()

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust SDK host backends')
    def test_isolated_module_reads_rust_backed_hosted_eye_source(self):
        verify(backend='rust')


if __name__ == '__main__':
    if '--report' in sys.argv[1:]:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--report', action='store_true')
        parser.add_argument('--module', type=Path, help='Use this managed module and its packaged native SDK')
        module = parser.parse_args().module
        print(json.dumps({backend: verify(module, backend=backend) for backend in ('python', 'rust')}, indent=2))
    else:
        unittest.main()
