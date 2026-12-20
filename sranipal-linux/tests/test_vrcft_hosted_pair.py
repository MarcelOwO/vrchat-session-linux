"""Verify simultaneous tracked eyes and mouth over the regular combined launcher's host."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest

from sranipal_linux.eye_postprocess import EyePostprocessor
from sranipal_linux.facial_input import FacialInputServer
from sranipal_linux.facial_readiness import announce_facial_camera
from sranipal_linux.frames import LipWire
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.rust_library import default_library
from test_hosted_facial_host import image_sample, raw_sample
from test_vrcft_hosted_eye_source import APPLICATION, MODULE, SDK, TRIAL, EyeClient, Sensor, isolated_module, start_combined_host


class JointClient(EyeClient):
    channel = 'eye and lip'
    channel_mask = 3

    def match_update(self, body):
        self.received.append((TRIAL.ModuleEyeTrial.read_update(body)[0], TRIAL.ModuleLipTrial.read_update(body)[0]))


def verify(module=None, *, backend='python'):
    check = unittest.TestCase()
    missing_eyes = (float(2**32),) * 8
    missing_lips = (float(2**32),) * len(TRIAL.ModuleLipTrial.shapes)
    with ExitStack() as stack:
        producer, client, module = isolated_module(stack, module)
        server = FacialInputServer('injected facial input', directory=producer).start()
        stack.callback(server.close)
        sensor = Sensor('htc-buffer')
        host = start_combined_host(stack, sensor, backend)
        ready = stack.enter_context(announce_facial_camera(producer, 'both'))
        deadline = time.monotonic() + 5
        while not host.facial_input_status()['connected']:
            if time.monotonic() >= deadline:
                raise TimeoutError('External raw facial input handshake')
            time.sleep(.005)
        os.link(producer / 'eye.ports', client / 'eye.ports')
        trial = JointClient(module)
        stack.callback(trial.close)
        trial.start(str(client))
        child = trial.child
        trial.wait(lambda: trial.updates >= 3, 'Simultaneous module startup')
        check.assertTrue(all(pair == (missing_eyes, missing_lips) for pair in trial.received))

        lips = LipPostprocessor()
        eyes = EyePostprocessor()
        def feed_lip(index):
            raw = raw_sample(index)
            record = LipWire()
            record.weights[:] = lips.step(raw)
            stamp = time.monotonic_ns()
            server.publish(image_sample(index), raw, timestamp_ms=index*16, published_ns=stamp, generation=0)
            return TRIAL.ModuleLipTrial.sdk_values(record)

        matched, fractional_lip_vectors = set(), set()
        for index in range(1, 55):
            start = trial.updates
            left, right = ((.3, .575), (.62, .40), (.22, .75))[(index-1)//18]
            raw = [.95, left, right, .3, .6]
            record = sensor.feed(index, raw)
            values = eyes.step(raw, left_origin_valid=True, right_origin_valid=True)
            record.verbose.left.openness, record.verbose.right.openness = values[2:4]
            eye = TRIAL.ModuleEyeTrial.sdk_values(record)
            lip = feed_lip(index)
            pair = eye, lip
            trial.wait(lambda: pair in trial.received[start:], f'Binocular and facial sample {index} in one update')
            matched.add(pair)
            if any(0 < eye[i] < 1 for i in (3, 7)):
                fractional_lip_vectors.add(lip)
            if index == 1:
                ready.close()
        check.assertEqual(len(matched), 54)
        check.assertGreater(len(fractional_lip_vectors), 2)

        # Losing one accessory must not invalidate the other's new measurements.
        sensor.state.value = 'closed'
        start = trial.updates
        lip = feed_lip(55)
        trial.wait(lambda: (missing_eyes, lip) in trial.received[start:], 'Facial output after eye loss')
        sensor = Sensor('wearable-only')
        host.replace_service(sensor)
        server.close()
        trial.wait(lambda: not host.facial_input_status()['connected'], 'Facial input disconnected')
        start = trial.updates
        eye = TRIAL.ModuleEyeTrial.sdk_values(sensor.feed(56))
        trial.wait(lambda: (eye, missing_lips) in trial.received[start:], 'Recovered gaze after facial loss')
        check.assertIsNone(child.poll())
        check.assertIs(trial.child, child)
        check.assertFalse(any(producer.glob('*.frame')))
        check.assertFalse(any(client.glob('*.frame')))
        trial.close()
        check.assertTrue(trial.teardown)
        check.assertIsNone(trial.error)
        return dict(scope='Injected eye measurements and eye and facial inference, actual host and VRCFT ModuleProcess.',
                    hardware_tested=False, host_backend=backend, simultaneous_matched_updates=len(matched),
                    eye_fields_per_reply=8, facial_shapes_per_reply=len(lip),
                    distinct_facial_vectors_with_fractional_lids=len(fractional_lip_vectors),
                    facial_output_continued_after_eye_loss=True, wearable_gaze_recovered_after_facial_loss=True,
                    local_tracking_frames_written=False, same_module_process=True, teardown_acknowledged=True,
                    sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in (module, module.with_name('libSRanipal.so'), trial.executable)})


@unittest.skipUnless(all(p.is_file() for p in (MODULE, SDK, APPLICATION/'VRCFaceTracking.ModuleProcess')),
                     'Build the native SDK and VRCFT module and install VRCFaceTracking')
class HostedJointTests(unittest.TestCase):
    def test_isolated_joint_module(self):
        verify()

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust SDK host backends')
    def test_isolated_joint_module_with_rust_host(self):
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
