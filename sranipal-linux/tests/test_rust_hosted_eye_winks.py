"""Check independent model-predicted winks and reopening in the actual module process."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from sranipal_linux.frames import EyeDataV2
from sranipal_linux.rust_library import default_library
from test_rust_eye_replay import reference
from test_rust_eye_replay_vrcft import records
from test_rust_hosted_eye_prediction import APPLICATION, MODULE, private_runtime, run_module

FRAMES_PER_PHASE = 24
BOTH = (45, 245)
PHASES = (('warmup', BOTH), ('open', BOTH), ('left_wink', (165, 65)),
          ('reopen_after_left', BOTH), ('right_wink', (45, 5)), ('reopen_after_right', BOTH))


def verify_winks():
    check = unittest.TestCase()
    levels = [pair for _, pair in PHASES]
    with tempfile.TemporaryDirectory() as directory, private_runtime(Path(directory)):
        python_frames = reference(records(levels, FRAMES_PER_PHASE), 'htc-buffer')
    trial = run_module(records(levels, FRAMES_PER_PHASE))
    phases = []
    max_error = 0.
    for idx, (label, pair) in enumerate(PHASES[1:], start=1):
        start = 2 + idx * FRAMES_PER_PHASE
        samples = []
        for sequence in range(start, start + FRAMES_PER_PHASE):
            if sequence not in trial.matches_by_sequence:
                continue
            stamp, values = trial.matches_by_sequence[sequence]
            left, right = values[3], values[7]
            expected = EyeDataV2.from_buffer_copy(python_frames[sequence][0])
            check.assertEqual(stamp, expected.timestamp)
            for actual, predicted in ((left, expected.verbose.left.openness),
                                      (right, expected.verbose.right.openness)):
                max_error = max(max_error, abs(actual - predicted))
                check.assertAlmostEqual(actual, predicted, delta=2e-5)
            # Use the same close/open criteria as the module's existing wink counter.
            for actual, closed in ((left, label == 'left_wink'), (right, label == 'right_wink')):
                check.assertTrue(0. <= actual <= .3 if closed else .7 <= actual <= 1.,
                                 (label, sequence, left, right))
            samples.append((sequence, stamp, left, right))
        check.assertGreaterEqual(len(samples), 8, label)
        phases.append({'phase': label, 'image_levels': pair, 'distinct_sdk_frames_matched': len(samples),
                       'first_sequence': samples[0][0], 'last_sequence': samples[-1][0],
                       'source_duration_ms': samples[-1][1] - samples[0][1],
                       'left_openness_range': [min(s[2] for s in samples), max(s[2] for s in samples)],
                       'right_openness_range': [min(s[3] for s in samples), max(s[3] for s in samples)]})
    module = trial.report()
    for direction in ('left', 'right'):
        check.assertGreaterEqual(module['matched_wink_updates'][direction], 8)
    return {'phases': phases, 'module': module, 'max_openness_error_from_python': max_error}


@unittest.skipUnless(default_library().is_file() and MODULE.is_file()
                     and MODULE.with_name('libSRanipal.so').is_file()
                     and (APPLICATION / 'VRCFaceTracking.ModuleProcess').is_file(),
                     'Build the native predictor, SDK and module, and install VRCFaceTracking')
class WinkTests(unittest.TestCase):
    def test_winks_from_both_images_and_recovers_each_time(self):
        verify_winks()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps({
            'scope': 'Three generated stereo brightness patterns drive the camera CNN and continuous predictor through a private VRCFaceTracking module session. Wearable gaze identifiers change each frame. Wearable openness and validity stay constant.',
            'hardware_tested': False,
            'command': 'OPENBLAS_NUM_THREADS=2 PYTHONPATH=src:tests .venv/bin/python tests/test_rust_hosted_eye_winks.py --report',
            'sha256': {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in
                       [('rust_predictor', default_library()), ('module', MODULE),
                        ('module_sdk', MODULE.with_name('libSRanipal.so'))]},
            'result': verify_winks()
        }, indent=2))
    else:
        unittest.main()
