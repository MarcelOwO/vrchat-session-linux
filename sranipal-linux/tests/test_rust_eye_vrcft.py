"""Pass controlled Rust-projected eye frames through the rebuilt VRCFT module."""
from pathlib import Path
import struct
import tempfile
import time
import unittest

from sranipal_linux.eye_sdk import project_expressions
from sranipal_linux.eye_tracker import EyeExpressionResult
from sranipal_linux.frames import EyeDataV2
from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.rust_library import default_library
from test_rust_facial_vrcft import APPLICATION, MODULE, TRIAL


class HeldOpennessTrial(TRIAL.ModuleEyeTrial):
    """Measure independent holds from successive, freshly matched IPC updates."""
    def begin_hold(self, left, right):
        self.target = left, right
        self.matches_this_hold = 0
        self.first_ns = self.last_ns = None
        self.distinct_gazes = set()

    def match_update(self, body):
        super().match_update(body)
        values, gaze = self.read_update(body)
        now = time.monotonic_ns()
        if values not in self.latest_samples or (values[3], values[7]) != self.target:
            self.first_ns = self.last_ns = None
            self.distinct_gazes.clear()
            return
        if self.last_ns is None or now-self.last_ns > 150_000_000:
            self.first_ns = now
            self.distinct_gazes.clear()
        self.last_ns = now
        self.distinct_gazes.add(gaze)
        self.matches_this_hold += 1

    def held_seconds(self):
        return (self.last_ns-self.first_ns)/1e9 if self.last_ns is not None else 0.


def frame_for(sequence, pair, *, pupil_delta=0.):
    measured = EyeDataV2()
    measured.frame_sequence = sequence
    measured.timestamp = sequence * 17
    for side, horizontal, vertical, diameter in [(measured.verbose.left, .25, -.125, 4.),
                                                 (measured.verbose.right, -.125, .25, 5.)]:
        side.validity = 15
        side.direction.x = horizontal + (sequence % 32)/64
        side.direction.y = vertical
        side.direction.z = 1.
        side.pupil_diameter_mm = diameter + pupil_delta
        side.openness = 1.
    processed = (1., 0., *pair, .25, .5, .375, .625, .125, .75, *([0.]*20))
    expression = EyeExpressionResult(sequence, measured.timestamp, True, True, (0.,)*5, processed)
    projection = project_expressions(expression, measured, backend='rust')
    auxiliary = bytes(measured.verbose) + struct.pack('<6f', *processed[:6]) + bytes(20000) + struct.pack('<30f', *processed)
    return projection, auxiliary


def run_trial(directory):
    trial = HeldOpennessTrial(MODULE, APPLICATION)
    holds = []
    sequence = 0
    with FrameLease(('eye',), directory=directory) as publish:
        try:
            for pair in [(1., 1.), (.375, .625), (.625, .375)]:
                trial.begin_hold(*pair)
                deadline = time.monotonic() + 5
                while trial.held_seconds() < .5 or len(trial.distinct_gazes) < 8:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f'No sustained VRCFT match for eye openness {pair}: {trial.report()}')
                    sequence += 1
                    frame, auxiliary = frame_for(sequence, pair)
                    publish(frame, eye_aux=auxiliary)
                    sample = read_live_frame('eye', directory=directory)
                    trial.observe(sample)
                    if trial.child is None:
                        trial.start(directory)
                    trial.poll()
                    time.sleep(.012)
                holds.append({'left_openness': pair[0], 'right_openness': pair[1],
                              'held_seconds': trial.held_seconds(), 'distinct_matched_gazes': len(trial.distinct_gazes),
                              'matching_updates': trial.matches_this_hold})
        finally:
            trial.close()
    return {'producer_frames': sequence, 'unified_eye_data': trial.report(), 'holds': holds}


@unittest.skipUnless(default_library().is_file(), 'Build the Rust projection library first')
@unittest.skipUnless(MODULE.is_file() and MODULE.with_name('libSRanipal.so').is_file()
                     and (APPLICATION/'VRCFaceTracking.ModuleProcess').is_file(),
                     'Build the Linux SRanipal module and install VRCFaceTracking')
class RustEyeVrcftTests(unittest.TestCase):
    def test_swapping_held_openness_maps_to_distinct_eyes_with_changing_gaze(self):
        with tempfile.TemporaryDirectory(prefix='srl-rust-eye-vrcft-') as directory:
            result = run_trial(Path(directory))
        self.assertTrue(result['unified_eye_data']['passed'], result)
        for hold in result['holds']:
            self.assertGreaterEqual(hold['held_seconds'], .5)
            self.assertGreaterEqual(hold['distinct_matched_gazes'], 8)
        self.assertGreater(result['unified_eye_data']['matched_gaze_component_span'], .1)
        self.assertTrue(all(result['unified_eye_data']['matched_intermediate_openness_updates'].values()))


if __name__ == '__main__':
    unittest.main()
