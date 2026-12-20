"""Read a native wearable producer's synthetic USB gaze in an isolated VRCFT module."""
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest

from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL


class ModuleTrial(TRIAL.ModuleEyeTrial):
    def __init__(self):
        super().__init__(MODULE, APPLICATION)
        self.sequences = {}
        self.matched = {}
        self.last_request = 0.
        self.closed_at = None
        self.expired_updates = 0
        self.unavailable_updates = 0

    def _send(self, kind, payload=b''):
        if kind == TRIAL.UPDATE:
            self.last_request = time.monotonic()
        super()._send(kind, payload)

    def observe(self, frame):
        super().observe(frame)
        values = self.sdk_values(frame.data)
        self.sequences[values] = frame.data.frame_sequence

    def match_update(self, body):
        previous = self.matches
        super().match_update(body)
        values, _ = self.read_update(body)
        if self.matches > previous:
            self.matched[self.sequences[values]] = values
        if self.closed_at is not None and self.last_request >= self.closed_at + .5:
            self.expired_updates += 1
            self.unavailable_updates += all(value == TRIAL._INVALID for value in values)


def compare():
    from test_rust_eye_acquisition import acquired_eye_frames
    check = unittest.TestCase()
    trial = ModuleTrial()
    # Both directions move on every frame. Distinct rays identify the actual
    # producer sequence in a module update, whose payload has no sequence field.
    samples = [(i + 101, (1 if i % 2 else -1) * (12000 + i * 213)) for i in range(60)]
    published = []
    with tempfile.TemporaryDirectory(prefix='srl-native-eye-module-') as tmp:
        root = Path(tmp)
        frames = root / 'frames'
        try:
            with acquired_eye_frames(root, samples) as sequences:
                for sequence in sequences:
                    frame = read_live_frame('eye', directory=frames)
                    check.assertIsNotNone(frame)
                    check.assertEqual(frame.data.frame_sequence, sequence)
                    published.append(sequence)
                    trial.observe(frame)
                    if trial.child is None:
                        trial.start(frames)
                    until = time.monotonic() + .025
                    while time.monotonic() < until and sequence not in trial.matched:
                        trial.poll()
                        time.sleep(.002)
            check.assertFalse((frames / 'eye.frame').exists())
            trial.closed_at = time.monotonic()
            while not trial.expired_updates:
                if time.monotonic() - trial.closed_at > 3:
                    raise TimeoutError('No module update after native eye shutdown')
                trial.poll()
                time.sleep(.004)
        finally:
            trial.close()
    check.assertEqual(published, [sequence for sequence, _ in samples])
    check.assertTrue(trial.initialized and trial.teardown and trial.error is None, trial.report())
    check.assertGreaterEqual(len(trial.matched), 2, trial.report())
    check.assertEqual(trial.expired_updates, trial.unavailable_updates)
    eyes = {}
    for name, index in [('left', 0), ('right', 4)]:
        values = [row[index] for row in trial.matched.values()]
        check.assertLess(min(values), -.1)
        check.assertGreater(max(values), .1)
        eyes[name] = [min(values), max(values)]
    return {
        'scope': 'One native eye generation with simulated USB and an isolated VRCFaceTracking module',
        'producer_entrypoint': 'sranipal_runtime::eye_device::run_generation',
        'hardware_tested': False, 'sdk_frames_published': len(published),
        'distinct_sequences_matched': len(trial.matched),
        'matched_gaze_x_ranges': eyes, 'initialized': trial.initialized,
        'invalid_updates_after_shutdown': trial.unavailable_updates,
        'teardown_acknowledged': trial.teardown,
        'module_sha256': hashlib.sha256(MODULE.read_bytes()).hexdigest(),
    }


@unittest.skipUnless(shutil.which('cargo') and MODULE.is_file() and MODULE.with_name('libSRanipal.so').is_file()
                     and (APPLICATION / 'VRCFaceTracking.ModuleProcess').is_file(),
                     'Requires Cargo, the Linux tracking module and the VRCFT module process')
class AcquisitionModuleTests(unittest.TestCase):
    def test_native_device_gaze_reaches_module_and_expires_after_shutdown(self):
        compare()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(compare(), indent=2))
    else:
        unittest.main()
