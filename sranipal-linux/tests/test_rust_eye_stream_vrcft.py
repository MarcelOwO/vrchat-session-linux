"""Observe the established Rust eye stream through one isolated VRCFT module."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_replay import ASSETS, gaze
from test_rust_eye_replay_vrcft import PER_IMAGE, ReplayTrial, records
from test_rust_eye_stream import EXE, exchange, wire
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL


class ClockTrial(ReplayTrial):
    def __init__(self):
        super().__init__()
        self.gap_since = None
        self.expired_updates = self.invalid_updates = 0
        self.update_requested_at = None

    def _send(self, kind, payload=b''):
        if kind == TRIAL.UPDATE:
            self.update_requested_at = time.monotonic()
        super()._send(kind, payload)

    def match_update(self, body):
        super().match_update(body)
        # Only count replies to requests sent after the last frame expired.
        if self.gap_since is not None and self.update_requested_at - self.gap_since >= .5:
            values, _ = self.read_update(body)
            self.expired_updates += 1
            self.invalid_updates += all(v == TRIAL._INVALID for v in values)

    def phase(self, first, end):
        samples = {seq: values for seq, (_, values) in self.matches_by_sequence.items()
                   if first <= seq < end}
        fractional = [v for v in samples.values()
                      if .3 < v[3] < .7 and .3 < v[7] < .7 and abs(v[3] - v[7]) > .05]
        return {
            'distinct_fresh_matches': len(samples),
            'sdk_sequence_range': [min(samples), max(samples)] if samples else None,
            'gaze_x_span': [max(v[k] for v in samples.values()) - min(v[k] for v in samples.values())
                           for k in (0, 4)] if samples else [],
            'distinct_asymmetric_fractional_eyelid_matches': len(fractional),
            'fractional_left_right_example': [fractional[0][3], fractional[0][7]] if fractional else None,
        }


def send(producer, message, offset):
    # Wall-clock monotonic publication stamps let the real SDK enforce freshness.
    # Each trace row supplies one completion within the platform bulk-read size.
    data = wire(message)
    for i in range(0, len(data), 16000):
        us = time.monotonic_ns() // 1000
        row = dict(now_us=us, usb_hex=data[i:i+16000].hex())
        if offset is not None:
            row['sample'] = [us, us-offset, us]
        ack = exchange(producer, row)
    return ack


def verify():
    check = unittest.TestCase()
    trial = ClockTrial()
    frames = stale_drops = 0
    first_child = None
    boundary = 2 * PER_IMAGE
    with tempfile.TemporaryDirectory(prefix='srl-eye-stream-module-') as name:
        directory = Path(name)
        args = [EXE, '--frame-dir', directory, '--channel', '3', '--association', 'htc-buffer',
                '--assets', ASSETS, '--max-clock-age-ms', '30', '--sync-interval-ms', '.001']
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as producer:
            try:
                for message, offset in records():
                    if frames == boundary and trial.gap_since is None and not stale_drops:
                        check.assertTrue(trial.initialized)
                        trial.gap_since = time.monotonic()
                        time.sleep(.04)
                        # Continue sending wearable measurements while the clock is
                        # unavailable. None may refresh the old frame's SDK stamp.
                        while (time.monotonic() - trial.gap_since < .68 or not trial.expired_updates):
                            if time.monotonic() - trial.gap_since > 3.:
                                raise TimeoutError('module did not report unavailable eyes during the clock gap')
                            ack = send(producer, gaze(5000 + stale_drops, 0)[0], None)
                            check.assertEqual(ack['sequences'], [])
                            stale_drops += 1
                            trial.poll()
                            time.sleep(.01)
                        check.assertEqual(stale_drops, ack['clock_age_dropped_measurements'])
                    # The third image pair arrives under a stale clock. Only
                    # the next wearable read supplies a fresh clock exchange.
                    in_gap = trial.gap_since is not None and message.opcode != 0x505
                    ack = send(producer, message, None if in_gap else offset)
                    if message.opcode == 0x505:
                        trial.gap_since = None
                        frames += 1
                        check.assertEqual(ack['sequences'], [frames+1])
                        frame = read_live_frame('eye', directory=directory)
                        check.assertIsNotNone(frame)
                        trial.observe(frame)
                        if trial.child is None:
                            trial.start(directory)
                            first_child = trial.child
                    if trial.child is not None:
                        trial.poll()
                    time.sleep(.012)
                final = exchange(producer, {'disconnect': True})
                check.assertTrue(final['disconnected'])
                check.assertEqual(final['frames_published'], frames)
                check.assertFalse((directory/'eye.frame').exists())
                check.assertEqual(producer.wait(timeout=4), 0)
                check.assertIs(trial.child, first_child)
                check.assertIsNone(first_child.poll())
            finally:
                try:
                    trial.close()
                finally:
                    if producer.poll() is None:
                        producer.kill()
    module = trial.report()
    check.assertTrue(module['passed'], module)
    check.assertEqual(trial.invalid_updates, trial.expired_updates)
    phases = {'before_clock_loss': trial.phase(2, 2+boundary),
              'after_clock_refresh': trial.phase(2+boundary, 2+frames)}
    for phase in phases.values():
        check.assertGreaterEqual(phase['distinct_fresh_matches'], 16, phase)
        check.assertGreaterEqual(phase['distinct_asymmetric_fractional_eyelid_matches'], 6, phase)
        check.assertTrue(all(span > .12 for span in phase['gaze_x_span']), phase)
    binaries = {'stream': EXE, 'module': MODULE, 'sdk': MODULE.with_name('libSRanipal.so'),
                'module_process': APPLICATION / 'VRCFaceTracking.ModuleProcess'}
    return dict(scope='Synthetic platform USB and clock exchanges, native Rust stereo inference and SDK publication, isolated VRCFaceTracking module process.',
                hardware_tested=False, same_module_process=True,
                sha256={name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in binaries.items()},
                projected_frames=frames, stale_measurements_dropped=stale_drops,
                updates_all_eight_values_invalid_after_sdk_expiry=trial.invalid_updates,
                phases=phases, module=module, output_removed_on_disconnect=True)


@unittest.skipUnless(EXE.is_file() and MODULE.is_file() and MODULE.with_name('libSRanipal.so').is_file()
                     and (APPLICATION/'VRCFaceTracking.ModuleProcess').is_file(),
                     'Build eye streaming and the Linux bridge, and install VRCFaceTracking first')
class StreamVrcftTests(unittest.TestCase):
    def test_model_eyelids_and_gaze_resume_after_clock_outage(self):
        verify()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(verify(), indent=2))
    else:
        unittest.main()
