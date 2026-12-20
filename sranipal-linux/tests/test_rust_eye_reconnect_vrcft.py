"""Keep a real VRCFT eye module running across a simulated USB disconnect."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest

from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.rust_library import default_library
from test_rust_eye_discovery_service import scenario
from test_rust_eye_replay import gaze
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL


class ReconnectTrial(TRIAL.ModuleEyeTrial):
    def __init__(self):
        super().__init__(MODULE, APPLICATION)
        self.phase = None
        self.generation = {}
        self.sent = 0
        self.sequences = {}
        self.last_frame = None
        self.gap_seconds = 0.
        self.gap_updates = 0
        self.gap_started = None
        self.expired_gap_updates = 0
        self.invalidated_gap_updates = 0
        self.process = None
        self.phase_started = None

    def match_update(self, body):
        previous = self.matches
        super().match_update(body)
        if self.phase == 'disconnected':
            self.gap_updates += 1
            if time.monotonic() - self.gap_started >= .5:
                self.expired_gap_updates += 1
                values, _ = self.read_update(body)
                if all(v == TRIAL._INVALID for v in values):
                    self.invalidated_gap_updates += 1
        if self.matches != previous:
            values, _ = self.read_update(body)
            sequence = self.sequences[values]
            self.generation[self.phase][sequence] = values[0], values[4]

    def next_event(self, directory, first):
        phase = 'original' if first else 'returned'
        if self.phase != phase:
            if not first and self.phase != 'disconnected':
                raise AssertionError('second stream started without a disconnect')
            self.phase = phase
            self.phase_started = time.monotonic()
            self.sent = 0
            self.generation[phase] = {}
            self.sequences.clear()
            self.latest_samples.clear()
            self.last_frame = None

        base = 1000 if first else 9000
        frame = read_live_frame('eye', directory=directory, skip_identity=self.last_frame)
        if frame is not None:
            seq = frame.data.frame_sequence
            if not base <= seq < base + self.sent:
                raise AssertionError(f'unexpected SDK sequence in {phase}: {seq}')
            self.last_frame = frame.identity
            self.observe(frame)
            values = self.sdk_values(frame.data)
            if values in self.sequences:
                raise AssertionError('gaze cannot identify a unique SDK sequence')
            self.sequences[values] = seq
            if self.child is None:
                self.start(directory)
                self.process = self.child

        if self.child is not None:
            if self.process is not self.child:
                raise AssertionError('module process changed during reconnect')
            self.poll()
        if len(self.generation[phase]) >= 16:
            return None
        if time.monotonic() - self.phase_started > 8:
            raise TimeoutError(f'Insufficient fresh VRCFT matches in {phase}: {self.report()}')
        # Distinct signed Q16 values in disjoint ranges keep a buffered reply
        # from the first session from satisfying any second-session match.
        fixed = (4000 + (self.sent * 2347) % 31013) * (1 if first else -1)
        sequence = base + self.sent
        self.sent += 1
        time.sleep(.012)
        message, _ = gaze(sequence, 0, x_fixed=fixed)
        return message

    def disconnected(self, directory):
        if self.phase == 'disconnected':
            return
        if self.phase != 'original' or self.process is not self.child or not self.initialized:
            raise AssertionError('disconnect before module initialized')
        self.phase = 'disconnected'
        self.latest_samples.clear()
        self.sequences.clear()
        start = self.gap_started = time.monotonic()
        # The missing-file interval exceeds the 500 ms SDK freshness window.
        while time.monotonic() - start < .65 or not self.expired_gap_updates:
            if time.monotonic() - start > 3:
                raise TimeoutError('no module updates during simulated disconnect')
            if read_live_frame('eye', directory=directory) is not None:
                raise AssertionError('eye frame available while transport is disconnected')
            self.poll()
            time.sleep(.005)
        self.gap_seconds = time.monotonic() - start

    def results(self):
        phases = {}
        for phase, mapping in self.generation.items():
            xs = list(zip(*mapping.values()))
            phases[phase] = {
                'distinct_fresh_matches': len(mapping),
                'sdk_sequence_range': [min(mapping), max(mapping)],
                'left_gaze_x_range': [min(xs[0]), max(xs[0])],
                'right_gaze_x_range': [min(xs[1]), max(xs[1])],
            }
        return {
            'phases': phases,
            'gap_seconds': self.gap_seconds,
            'gap_updates': self.gap_updates,
            'updates_after_500ms_without_a_frame': self.expired_gap_updates,
            'all_eight_fields_invalid_after_500ms': self.invalidated_gap_updates,
            'same_module_process': self.child is self.process,
            'module': self.report(),
        }


def verify(library):
    check = unittest.TestCase()
    trial = ReconnectTrial()
    try:
        reconnect = scenario(check, 'rust', False, library, probe=trial)
    finally:
        trial.close()
    report = trial.results()
    check.assertTrue(report['module']['passed'], report)
    check.assertTrue(report['same_module_process'])
    check.assertGreaterEqual(report['gap_seconds'], .5)
    check.assertGreater(report['updates_after_500ms_without_a_frame'], 0)
    check.assertEqual(report['all_eight_fields_invalid_after_500ms'],
                      report['updates_after_500ms_without_a_frame'])
    check.assertEqual(set(report['phases']), {'original', 'returned'})
    for phase in report['phases'].values():
        check.assertGreaterEqual(phase['distinct_fresh_matches'], 16)
        for key in ('left_gaze_x_range', 'right_gaze_x_range'):
            low, high = phase[key]
            check.assertGreater(high - low, .15)
    for key in ('left_gaze_x_range', 'right_gaze_x_range'):
        a, b = (p[key] for p in report['phases'].values())
        check.assertTrue(a[1] < b[0] or b[1] < a[0])
    return {'sdk_reconnect': reconnect, 'vrcft_reconnect': report}


@unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY') and MODULE.is_file()
                     and MODULE.with_name('libSRanipal.so').is_file()
                     and (APPLICATION / 'VRCFaceTracking.ModuleProcess').is_file(),
                     'Select the C SDK, build the bridge and install VRCFaceTracking')
class EyeReconnectVrcftTests(unittest.TestCase):
    def test_module_receives_fresh_unique_gaze_after_native_rediscovery(self):
        verify(os.environ['SRANIPAL_TEST_LIBRARY'])


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        library = os.environ['SRANIPAL_TEST_LIBRARY']
        report = verify(library)
        paths = {
            'sdk_in_test_process': Path(library), 'rust_ffi': default_library(),
            'vrcft_module': MODULE, 'sdk_in_module_process': MODULE.with_name('libSRanipal.so'),
            'vrcft_module_process': APPLICATION / 'VRCFaceTracking.ModuleProcess',
        }
        print(json.dumps({
            'scope': 'Simulated USB transport and sysfs; actual Python eye service, Rust discovery/supervision, C SDK and isolated VRCFaceTracking module process.',
            'hardware_tested': False,
            'match_method': 'All eight unified eye values match a fresh SDK sample. Unique gaze values identify the SDK sequence, and disjoint ranges distinguish the two connections.',
            'command': 'PYTHONPATH=src:tests SRANIPAL_TEST_LIBRARY="$PWD/build/native/libSRanipal.so" .venv/bin/python tests/test_rust_eye_reconnect_vrcft.py --report',
            'sha256': {name: hashlib.sha256(p.read_bytes()).hexdigest() for name, p in paths.items()},
            'trial': report,
        }, indent=2))
    else:
        unittest.main()
