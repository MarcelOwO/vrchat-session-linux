"""Check the facial channel of one VRCFT module during eye rediscovery."""
import json
import os
import sys
import time
import unittest

from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.frames import LipWire
from sranipal_linux.lip_shapes import LipShapeV2
from test_rust_eye_discovery_service import scenario
from test_rust_eye_reconnect_vrcft import ReconnectTrial
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL


class JointReconnectTrial(ReconnectTrial):
    channel, channel_mask = 'eye and lip', 3

    def __init__(self):
        super().__init__()
        self.lip_writer = None
        self.sequence = 0
        self.preview = bytes(800 * 400)
        self.facial_samples = {}
        self.matched_jaw = {p: set() for p in ('original', 'disconnected', 'returned')}

    def start(self, directory):
        self.lip_writer = FrameLease(('lip',), directory=directory)
        self.publish_lip()
        super().start(directory)

    def publish_lip(self):
        frame = LipWire()
        self.sequence += 1
        frame.frame = frame.time = self.sequence
        # Hold positions across several IPC polls so different polling rates
        # can still observe both. JawRight identifies the individual samples.
        frame.weights[LipShapeV2.JawOpen] = .125 if (self.sequence // 4) % 2 else .75
        # This exact float distinguishes each sample even when its jaw repeats.
        frame.weights[LipShapeV2.JawRight] = self.sequence / 8192
        frame.weights[LipShapeV2.CheekPuffLeft] = .375
        self.lip_writer(frame, preview=self.preview)
        key = TRIAL.ModuleLipTrial.sdk_values(frame)
        self.facial_samples[key] = (self.phase, time.monotonic(), self.sequence)

    def poll(self, *, stopping=False):
        if not stopping:
            self.publish_lip()
        super().poll(stopping=stopping)

    def disconnected(self, directory):
        if self.phase == 'disconnected':
            return
        super().disconnected(directory)
        # On a busy runner, give IPC time to observe both facial values.
        samples = self.matched_jaw['disconnected']
        while len(samples) < 3 or len({jaw for _, jaw in samples}) < 2:
            if time.monotonic() - self.gap_started > 3:
                raise TimeoutError('No changing facial data while the eye tracker was absent')
            self.poll()
            time.sleep(.005)
        self.gap_seconds = time.monotonic() - self.gap_started

    def match_update(self, body):
        super().match_update(body)
        eyes, _ = self.read_update(body)
        lips, _ = TRIAL.ModuleLipTrial.read_update(body)
        sample = self.facial_samples.get(lips)
        now = time.monotonic()
        if sample is None:
            return
        phase, stamp, sequence = sample
        if phase != self.phase or now - stamp >= .5:
            return
        if phase == 'disconnected':
            if now - self.gap_started < .5 or any(v != TRIAL._INVALID for v in eyes):
                return
        elif eyes not in self.latest_samples:
            return
        self.matched_jaw[phase].add((sequence, lips[0]))

    def close(self):
        try:
            super().close()
        finally:
            if self.lip_writer is not None:
                self.lip_writer.close()


def verify(library):
    trial = JointReconnectTrial()
    check = unittest.TestCase()
    try:
        scenario(check, 'rust', False, library, probe=trial)
    finally:
        trial.close()
    result = trial.results()
    check.assertTrue(result['same_module_process'] and result['module']['passed'], result)
    check.assertEqual(trial.invalidated_gap_updates, trial.expired_gap_updates)
    by_phase = {}
    for phase, samples in trial.matched_jaw.items():
        check.assertGreaterEqual(len(samples), 3, phase)
        check.assertEqual({jaw for _, jaw in samples}, {.125, .75}, phase)
        by_phase[phase] = {'distinct_facial_samples': len(samples), 'jaw_range': [.125, .75]}
    return {
        'scope': 'Isolated module process using simulated eye USB and synthetic final facial SDK frames.',
        'hardware_tested': False, 'same_module_process': result['same_module_process'],
        'gap_seconds': trial.gap_seconds, 'invalid_eye_updates_after_500ms': trial.invalidated_gap_updates,
        'teardown_acknowledged': result['module']['teardown_acknowledged'],
        'matched_facial_data': by_phase,
        'match_conditions': f'All {len(TRIAL.ModuleLipTrial.shapes)} facial values match a fresh sample from the same phase. Both connected phases also match fresh binocular eye values. Disconnect matches require all eight eye values invalid more than 500 ms into the gap.',
    }


@unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY') and MODULE.is_file()
                     and MODULE.with_name('libSRanipal.so').is_file()
                     and (APPLICATION / 'VRCFaceTracking.ModuleProcess').is_file(),
                     'Select the C SDK, build the module, and install VRCFaceTracking')
class JointReconnectTests(unittest.TestCase):
    def test_facial_motion_continues_while_eye_recovers(self):
        verify(os.environ['SRANIPAL_TEST_LIBRARY'])


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(verify(os.environ['SRANIPAL_TEST_LIBRARY']), indent=2))
    else:
        unittest.main()
