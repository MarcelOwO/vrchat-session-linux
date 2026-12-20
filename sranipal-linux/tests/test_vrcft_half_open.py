"""Half-open eyelids must remain attributable to fresh frames at ModuleProcess receive time."""
import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.frames import EyeDataV2
from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.rust_library import default_library
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL, frame_for


class HalfOpenTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name, 'VRCFaceTracking.ModuleProcess')
        path.touch()
        self.trial = TRIAL.ModuleEyeTrial(path, path.parent)

    def publish(self, seq, ms, *, gaze=None, pair=(.375, .625)):
        frame = EyeDataV2(frame_sequence=seq, timestamp=seq * 8)
        for eye, openness in zip((frame.verbose.left, frame.verbose.right), pair):
            eye.validity = 10
            eye.openness = openness
            eye.direction.x = (seq if gaze is None else gaze) / 128
        self.trial.observe(SimpleNamespace(data=frame, published_monotonic_ns=ms * 1_000_000))
        body = bytearray(424)
        struct.pack_into('<8f', body, 12, *self.trial.sdk_values(frame))
        return body

    def receive(self, body, ms):
        with patch.object(TRIAL.time, 'monotonic_ns', return_value=ms * 1_000_000):
            self.trial.match_update(body)

    def report(self):
        return self.trial.report()['matched_bilateral_half_open']

    def test_inclusive_time_thresholds_and_duplicate_sdk_callbacks(self):
        for i in range(6):
            body = self.publish(i, i * 100)
            self.receive(body, i * 100)
            for delta in (1, 10, 25):
                self.receive(body, i * 100 + delta)
            if i < 5:
                self.assertFalse(self.report()['passed'])
        self.assertEqual(self.report(), dict(passed=True, longest_hold_ms=500., distinct_frames_in_longest_hold=6))

    def test_ambiguous_values_and_republished_one_sdk_identity(self):
        for i in range(31):
            body = self.publish(i, i * 25, gaze=0)
            self.receive(body, i * 25)
        self.assertEqual(self.report()['distinct_frames_in_longest_hold'], 1)
        self.trial.observe(None)
        for i in range(31):
            body = self.publish(33, 1000 + i * 25, gaze=i)
            self.receive(body, 1000 + i * 25)
        self.assertEqual(self.report()['distinct_frames_in_longest_hold'], 1)
        self.assertFalse(self.report()['passed'])

    def test_repeated_alternating_vectors_cannot_prove_new_reads(self):
        for i in range(13):
            self.receive(self.publish(i, i * 60, gaze=i % 2), i * 60)
        self.assertEqual(self.report(), dict(passed=False, longest_hold_ms=60., distinct_frames_in_longest_hold=2))

    def test_ambiguous_first_reply_cannot_select_newest_frame(self):
        self.publish(1, 0, gaze=5)
        body = self.publish(2, 80, gaze=5)
        self.receive(body, 80)
        self.assertEqual(self.report()['distinct_frames_in_longest_hold'], 0)

    def test_invalid_module_eyelids_and_sdk_loss_break_short_holds(self):
        for gap in ('loss', 'one-eye', 'invalid', 'source-only'):
            with self.subTest(gap=gap):
                self.trial.observe(None)
                for i in range(4):
                    self.receive(self.publish(i, 100 * i), 100 * i)
                if gap == 'loss':
                    self.trial.observe(None)
                else:
                    body = self.publish(4, 350, pair=(.5, 1.))
                    if gap == 'invalid':
                        struct.pack_into('<f', body, 40, TRIAL._INVALID)
                    if gap != 'source-only':
                        self.receive(body, 350)
                for i in range(4, 8):
                    self.receive(self.publish(i + 1, 100 * i), 100 * i)
                self.assertEqual(self.report()['longest_hold_ms'], 300.)
                self.assertFalse(self.report()['passed'])

    def test_source_age_poll_backlog_and_gaps_are_measured_on_both_clocks(self):
        cases = [
            ([0, 100, 200, 300, 400, 500], [101, 201, 301, 401, 501, 601], 0),
            ([0, 100, 200, 300, 400, 500], [100, 110, 200, 300, 400, 500], 400),
            ([0, 100, 201, 300, 400, 500], [0, 100, 201, 300, 400, 500], 299),
            ([0, 100, 200, 300, 400, 500], [0, 100, 205, 300, 400, 500], 295),
        ]
        for source, received, duration in cases:
            with self.subTest(source=source, received=received):
                self.trial.observe(None)
                for seq, (stamp, now) in enumerate(zip(source, received)):
                    self.receive(self.publish(seq, stamp), now)
                self.assertEqual(self.report()['longest_hold_ms'], duration)
                self.assertFalse(self.report()['passed'])


@unittest.skipUnless(default_library().is_file() and all(path.is_file() for path in
                     (MODULE, MODULE.with_name('libSRanipal.so'), APPLICATION/'VRCFaceTracking.ModuleProcess')),
                     'Build the Rust SDK projection and Linux module and install VRCFaceTracking')
class ManagedHalfOpenTests(unittest.TestCase):
    def exercise(self):
        phases = {}
        trial = TRIAL.ModuleEyeTrial(MODULE, APPLICATION)
        with tempfile.TemporaryDirectory(prefix='srl-half-open-') as name, FrameLease(('eye',), directory=name) as publish:
            directory = Path(name)
            sequence = 0

            def step(*, fixed_vector=False, same_record=False):
                nonlocal sequence
                if not same_record:
                    sequence += 1
                frame, auxiliary = frame_for(1 if fixed_vector else sequence, (.375, .625),
                                             pupil_delta=0. if fixed_vector else sequence / 1024)
                frame.frame_sequence, frame.timestamp = sequence, sequence * 17
                publish(frame, eye_aux=auxiliary)
                trial.observe(read_live_frame('eye', directory=directory))
                if trial.child is None:
                    trial.start(directory)
                trial.poll()
                time.sleep(.012)

            try:
                step(fixed_vector=True)
                deadline = time.monotonic() + 8
                while not trial.intermediate_openness['left']:
                    self.assertLess(time.monotonic(), deadline, trial.report())
                    step(fixed_vector=True, same_record=True)
                for same_record in (True, False):
                    first_seq, updates = sequence, trial.updates
                    until = time.monotonic() + .6
                    while time.monotonic() < until:
                        step(fixed_vector=True, same_record=same_record)
                    observed = trial.report()['matched_bilateral_half_open']
                    self.assertFalse(observed['passed'])
                    phase = 'repeated_sdk_identity' if same_record else 'new_sdk_identities_with_identical_vectors'
                    phases[phase] = dict(new_sdk_sequences=sequence - first_seq,
                                         module_updates=trial.updates - updates, **observed)
                self.assertGreater(trial.intermediate_openness['left'], 10)

                def moving(seconds):
                    until = time.monotonic() + seconds
                    while time.monotonic() < until:
                        step()

                moving(.32)
                (directory / 'eye.frame').unlink()
                trial.observe(read_live_frame('eye', directory=directory))
                moving(.32)
                phases['short_holds_separated_by_absent_sdk_frame'] = trial.report()['matched_bilateral_half_open']
                self.assertFalse(phases['short_holds_separated_by_absent_sdk_frame']['passed'])
                deadline = time.monotonic() + 5
                while not trial.report()['matched_bilateral_half_open']['passed']:
                    self.assertLess(time.monotonic(), deadline, trial.report())
                    step()
            finally:
                trial.close()
        result = trial.report()
        self.assertTrue(result['passed'], result)
        self.assertGreaterEqual(result['matched_bilateral_half_open']['distinct_frames_in_longest_hold'], 6)
        return {'scope': 'Synthetic Rust-projected Eye v2 frames matched to unified replies from a private '
                         'VRCFaceTracking.ModuleProcess. No headset was connected to the test.',
                'source_openness_left_right': [.375, .625], 'trial_phases': phases, 'final_module': result,
                'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                           (MODULE, MODULE.with_name('libSRanipal.so'), APPLICATION/'VRCFaceTracking.ModuleProcess')}}

    def test_real_process_rejects_repeated_vectors_and_recovers_after_frame_loss(self):
        self.exercise()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(ManagedHalfOpenTests().exercise(), indent=2))
    else:
        unittest.main()
