"""Check VRCFaceTracking's actual unified eye output across native USB recovery."""
import hashlib
import json
import shutil
import sys
import time
import unittest

from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_acquisition import fixture_binary
from test_rust_eye_acquisition_vrcft import ModuleTrial
from test_rust_eye_vrcft import APPLICATION, MODULE
from test_rust_native_eye_supervisor import LIBRARY, native_trial


class SupervisedModule(ModuleTrial):
    def __init__(self, check):
        super().__init__()
        self.check = check
        self.process = None
        self.gaps = {}

    def frame(self, directory, sequence):
        self.closed_at = None
        sample = read_live_frame('eye', directory=directory)
        self.check.assertIsNotNone(sample)
        self.check.assertEqual(sample.data.frame_sequence, sequence)
        self.observe(sample)
        if self.child is None:
            self.start(directory)
            self.process = self.child
        self.check.assertIs(self.process, self.child)
        until = time.monotonic() + .055
        while time.monotonic() < until and sequence not in self.matched:
            self.poll()
            time.sleep(.002)

    def gap(self, directory, name):
        self.check.assertTrue(self.initialized, self.report())
        self.check.assertIs(self.process, self.child)
        self.check.assertIsNone(self.child.poll())
        self.latest_samples.clear()
        self.closed_at = time.monotonic()
        self.expired_updates = self.unavailable_updates = 0
        while self.expired_updates < 4:
            self.check.assertIsNone(read_live_frame('eye', directory=directory))
            self.poll()
            if time.monotonic() - self.closed_at > 4:
                raise TimeoutError(f'No module response during {name}: {self.report()}')
            time.sleep(.004)
        self.check.assertEqual(self.unavailable_updates, self.expired_updates, name)
        self.gaps[name] = dict(responses_beyond_500ms=self.expired_updates,
                               all_eight_eye_values_invalid=self.unavailable_updates)


def compare():
    results = {}
    check = unittest.TestCase()
    for name, replacement in [('original_returns', False), ('different_serial_at_original_port', True)]:
        trial = SupervisedModule(check)
        try:
            native = native_trial(check, replacement, samples_per_generation=28, observer=trial)
            check.assertIsNone(trial.child.poll())
        finally:
            trial.close()
        check.assertTrue(trial.report()['passed'], trial.report())
        phases = {}
        for phase, start in [('original', 41), ('returned', 73)]:
            matched = {seq: trial.matched[seq] for seq in range(start, start + 28) if seq in trial.matched}
            if replacement and phase == 'returned':
                check.assertFalse(matched)
                continue
            check.assertGreaterEqual(len(matched), 6, (phase, trial.report()))
            phases[phase] = {
                'distinct_matches': len(matched),
                'matched_sequence_range': [min(matched), max(matched)],
                'left_gaze_x_range': [min(row[0] for row in matched.values()), max(row[0] for row in matched.values())],
                'right_gaze_x_range': [min(row[4] for row in matched.values()), max(row[4] for row in matched.values())],
            }
        if not replacement:
            # X changes sign between generations. Buffered output from the
            # first connection cannot satisfy a match on the returning unit.
            check.assertGreater(phases['original']['left_gaze_x_range'][0], 0)
            check.assertLess(phases['returned']['left_gaze_x_range'][1], 0)
        results[name] = dict(matching_gaze=phases, missing_output=trial.gaps,
                             same_module_process=trial.child is trial.process,
                             teardown_acknowledged=trial.teardown,
                             returning_device_request_opcodes=native['returning_device_request_opcodes'])
    return dict(scope='Isolated VRCFaceTracking module reading the supervised Rust wearable USB producer',
                hardware_tested=False, module_sha256=hashlib.sha256(MODULE.read_bytes()).hexdigest(),
                module_sdk_sha256=hashlib.sha256(MODULE.with_name('libSRanipal.so').read_bytes()).hexdigest(),
                fixture_sha256=hashlib.sha256(fixture_binary().read_bytes()).hexdigest(), trials=results)


@unittest.skipUnless(shutil.which('cargo') and LIBRARY.is_file() and MODULE.is_file() and
                     MODULE.with_name('libSRanipal.so').is_file() and
                     (APPLICATION / 'VRCFaceTracking.ModuleProcess').is_file(),
                     'Requires Cargo, Linux SDK, tracking module and isolated VRCFT module process')
class NativeSupervisedModuleTests(unittest.TestCase):
    def test_one_module_follows_verified_usb_return_and_rejects_replacement(self):
        compare()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(compare(), indent=2))
    else:
        unittest.main()
