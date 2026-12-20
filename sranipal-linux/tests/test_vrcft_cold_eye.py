"""Start the real VRCFaceTracking eye module on a Rust camera before its first measurement."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from sranipal_linux.timed_eye_capture import write_event
from test_rust_eye_replay import EXE, capture, gaze, image
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, standalone_host, stop_client


# The wearable fixture has gaze X of +0.5 on the left and -0.5 on the right.
# VRCFaceTracking mirrors X and exposes gaze Y, pupil diameter and openness per eye.
MEASURED = (-.5, 1., .5, .5, .5, 1., .5, .5)
MISSING = (float(2**32),) * 8


class ColdEyeTrial(TRIAL.ModuleEyeTrial):
    def __init__(self):
        super().__init__(MODULE, APPLICATION)
        self.received = []

    def match_update(self, body):
        values, _ = self.read_update(body)
        self.received.append(values)

    def wait_until(self, predicate):
        deadline = time.monotonic() + 8
        while not predicate():
            self.poll()
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Eye init={self.initialized}, recent unified fields={self.received[-3:]}')
            time.sleep(.002)


def verify_cold_eye():
    check = unittest.TestCase()
    with tempfile.TemporaryDirectory(prefix='srl-cold-vrcft-') as tmp, ExitStack() as stack:
        root = Path(tmp)
        frames, reader = root / 'frames', root / 'reader'
        reader.mkdir(mode=0o700)
        host, _ = stack.enter_context(standalone_host(frames))
        # ModuleProcess can reach the portable SDK over the host's loopback ports only.
        os.link(frames / 'eye.ports', reader / 'eye.ports')
        recording = root / 'cold.eye'
        # A wearable-only stream ignores this single camera image. Do not put
        # the gaze measurement in the file until the real client is initialized.
        recording.write_bytes(capture([image(0, 1, 1)], 'wearable-only'))
        producer = stack.enter_context(subprocess.Popen(
            [EXE, '--input', recording, '--frame-dir', frames,
             '--event-interval-ms', '1500', '--hold-last-ms', '250'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        stack.callback(stop_client, producer)
        deadline = time.monotonic() + 5
        while not (frames / 'eye-camera.ready').is_file():
            check.assertIsNone(producer.poll())
            if time.monotonic() >= deadline:
                raise TimeoutError('Rust eye producer did not announce camera readiness')
            time.sleep(.002)
        # Pause this private replay while it still has no measurement. The test
        # can now wait for a real managed process of any startup speed.
        producer.send_signal(signal.SIGSTOP)
        _, status = os.waitpid(producer.pid, os.WUNTRACED)
        check.assertTrue(os.WIFSTOPPED(status))
        check.assertFalse((frames / 'eye.frame').exists())

        trial = ColdEyeTrial()
        stack.callback(trial.close)
        trial.start(reader)
        peer = trial.child
        trial.wait_until(lambda: trial.updates >= 3)
        check.assertTrue(trial.initialized)
        check.assertTrue(all(values == MISSING for values in trial.received), trial.received[:3])
        check.assertFalse((frames / 'eye.frame').exists())

        with recording.open('ab') as events:
            write_event(events, *gaze(42, 0, x_fixed=32768))
        producer.send_signal(signal.SIGCONT)
        trial.wait_until(lambda: MEASURED in trial.received)
        first_valid = trial.received.index(MEASURED)
        check.assertTrue(all(values == MISSING for values in trial.received[:first_valid]))
        check.assertIsNone(peer.poll())
        check.assertIs(trial.child, peer)
        check.assertFalse((reader / 'eye.frame').exists())
        trial.close()
        check.assertTrue(trial.teardown)
        check.assertIsNone(trial.error)

        out, err = producer.communicate(timeout=6)
        check.assertEqual(producer.returncode, 0, err)
        result = json.loads(out)
        check.assertEqual((result['frames_published'], result['last_sequence']), (1, 42))
        check.assertIsNone(host.poll())
        binaries = (EXE, DEFAULT_HOST, trial.executable, trial.module, trial.module.with_name(SDK.name))
        return dict(hardware_tested=False, producer='standalone Rust wearable replay', initialized_before_first_sample=True,
                    unified_field_order=['left_gaze_x', 'left_gaze_y', 'left_pupil_mm', 'left_openness',
                                         'right_gaze_x', 'right_gaze_y', 'right_pupil_mm', 'right_openness'],
                    cold_updates_checked=3, cold_unified_fields=trial.received[0], first_measured_sequence=result['last_sequence'],
                    first_measured_unified_fields=trial.received[first_valid], same_module_process=True,
                    reader_has_local_eye_frame=False, teardown_acknowledged=True,
                    sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in binaries})


@unittest.skipUnless(all(p.is_file() for p in (EXE, DEFAULT_HOST, MODULE, MODULE.with_name(SDK.name),
                                             APPLICATION/'VRCFaceTracking.ModuleProcess')),
                     'Build the Rust host, eye replay and local module and install VRCFaceTracking')
class VrcftColdEyeTests(unittest.TestCase):
    def test_module_initializes_before_first_sample_and_receives_measured_gaze(self):
        verify_cold_eye()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(verify_cold_eye(), indent=2))
    else:
        unittest.main()
