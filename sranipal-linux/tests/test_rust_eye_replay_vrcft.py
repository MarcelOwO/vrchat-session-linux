"""Exercise native replay through the actual VRCFaceTracking module process with synthetic eye events."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_replay import ASSETS, EXE, capture, gaze, image
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL

FRAME_COUNT = 144
PER_IMAGE = 48
SOURCE_TIMESTAMP_US = 123456789


def records(levels_by_phase=((75, 130), (100, 100), (70, 85)), frames_per_image=PER_IMAGE):
    for i in range(FRAME_COUNT):
        sequence = 2 + i
        if i % frames_per_image == 0:
            phase = 1 + i // frames_per_image
            levels = levels_by_phase[phase - 1]
            for side, level in enumerate(levels):
                yield image(side, sequence, phase, level=level)
        # Each gaze identifies exactly one source frame in this recording. The
        # module's unified reply has no SRanipal frame number or SDK timestamp.
        yield gaze(sequence, 12000 * i, x_fixed=(i - FRAME_COUNT // 2) * 512)


class ReplayTrial(TRIAL.ModuleEyeTrial):
    def __init__(self):
        super().__init__(MODULE, APPLICATION)
        self.samples = {}
        self.matches_by_sequence = {}

    def observe(self, frame):
        super().observe(frame)
        data = frame.data
        i = data.frame_sequence - 2
        if not 0 <= i < FRAME_COUNT:
            raise AssertionError(f'unexpected SDK frame number {data.frame_sequence}')
        expected_time = (SOURCE_TIMESTAMP_US + i * 12000) // 1000
        if data.timestamp != expected_time:
            raise AssertionError(f'SDK timestamp {data.timestamp} differs from {expected_time}')
        values = self.sdk_values(data)
        if values in self.samples and self.samples[values][0] != data.frame_sequence:
            raise AssertionError('ambiguous replay sample identity')
        self.samples[values] = (data.frame_sequence, data.timestamp)

    def match_update(self, body):
        previous = self.matches
        super().match_update(body)
        if self.matches == previous:
            return
        values, _ = self.read_update(body)
        sequence, timestamp = self.samples[values]
        self.matches_by_sequence[sequence] = (timestamp, values)

    def sdk_matches(self):
        paired = [(seq, stamp, values) for seq, (stamp, values) in sorted(self.matches_by_sequence.items())
                  if .3 < values[3] < .7 and .3 < values[7] < .7 and abs(values[3] - values[7]) > .05]
        spans = {}
        for side, idx in (('left', 0), ('right', 4)):
            gaze_x = [v[idx] for _, v in self.matches_by_sequence.values()]
            spans[side] = max(gaze_x) - min(gaze_x) if gaze_x else 0.
        examples = paired[::max(1, len(paired) // 3)][:3]
        return {
            'distinct_sdk_frames_matched': len(self.matches_by_sequence),
            'horizontal_gaze_span_by_eye': spans,
            'distinct_sdk_frames_with_asymmetric_intermediate_eyelids': len(paired),
            'intermediate_examples': [
                {'sdk_sequence': seq, 'sdk_timestamp_ms': stamp, 'left_openness': values[3],
                 'right_openness': values[7], 'left_gaze_x': values[0], 'right_gaze_x': values[4]}
                for seq, stamp, values in examples
            ],
        }


@contextmanager
def replay(directory, recording, interval_ms, hold_ms=0):
    args = [EXE, '--input', recording, '--frame-dir', directory, '--assets', ASSETS,
            '--event-interval-ms', str(interval_ms), '--hold-last-ms', str(hold_ms)]
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as producer:
        try:
            yield producer
        finally:
            if producer.poll() is None:
                producer.terminate()
                try:
                    producer.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    producer.kill()
                    producer.communicate()
                    raise


def producer_result(producer):
    stdout, stderr = producer.communicate(timeout=3)
    if producer.returncode:
        raise RuntimeError(f'Rust eye replay exited {producer.returncode}: {stderr}')
    return json.loads(stdout)


def initialize_module(trial, directory):
    # Initial(2) requires fresh SDK data while the external module starts.
    # Use separate native replay sequences so startup cannot count as a match.
    recording = directory / 'startup.events'
    first = 10000
    startup = [image(side, first, 1) for side in (0, 1)]
    startup.extend(gaze(first+i, i*100000, x_fixed=49152) for i in range(200))
    recording.write_bytes(capture(startup, 'htc-buffer'))
    with replay(directory, recording, 100) as producer:
        deadline = time.monotonic() + 15.
        while not trial.initialized:
            if producer.poll() is not None:
                raise RuntimeError(f'Native startup replay ended before VRCFT initialization: {producer_result(producer)}')
            if time.monotonic() >= deadline:
                raise TimeoutError('VRCFaceTracking did not initialize from the native startup replay')
            if trial.child is None:
                frame = read_live_frame('eye', directory=directory)
                if frame is not None and frame.data.frame_sequence >= first:
                    trial.start(directory)
            else:
                trial.poll()
            time.sleep(.002)
        producer.terminate()
        report = producer_result(producer)
    if not report['interrupted'] or report['frames_published'] < 1 or (directory/'eye.frame').exists():
        raise AssertionError(f'Native startup replay did not release its eye frame: {report}')
    return report


def run_trial(directory):
    recording = directory / 'synthetic.events'
    recording.write_bytes(capture(records(), 'htc-buffer'))
    trial = ReplayTrial()
    try:
        startup = initialize_module(trial, directory)
        with replay(directory, recording, 16, hold_ms=240) as producer:
            previous = None
            deadline = time.monotonic() + 15.
            while producer.poll() is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Rust eye replay VRCFaceTracking trial timed out')
                frame = read_live_frame('eye', directory=directory, skip_identity=previous)
                if frame is not None:
                    trial.observe(frame)
                    previous = frame.identity
                trial.poll()
                time.sleep(.002)
            producer_report = producer_result(producer)
    finally:
        trial.close()
    return {'startup_producer': startup, 'producer': producer_report, 'vrcft': trial.report(),
            'sdk_matches': trial.sdk_matches(), 'frame_removed_after_eof': not (directory/'eye.frame').exists()}


def verify(report):
    check = unittest.TestCase()
    producer, module, matches = report['producer'], report['vrcft'], report['sdk_matches']
    check.assertEqual(producer['frames_published'], FRAME_COUNT, report)
    check.assertEqual(producer['model_runs'], 3, report)
    check.assertEqual(producer['cache_hits'], FRAME_COUNT - 3, report)
    check.assertTrue(producer['eof'] and report['frame_removed_after_eof'], report)
    check.assertTrue(module['passed'], report)
    check.assertGreaterEqual(matches['distinct_sdk_frames_matched'], 32, report)
    check.assertGreaterEqual(matches['distinct_sdk_frames_with_asymmetric_intermediate_eyelids'], 8, report)
    for span in matches['horizontal_gaze_span_by_eye'].values():
        check.assertGreater(span, .2, report)


@unittest.skipUnless(EXE.is_file() and MODULE.is_file() and MODULE.with_name('libSRanipal.so').is_file()
                     and (APPLICATION / 'VRCFaceTracking.ModuleProcess').is_file(),
                     'Build eye replay and the Linux SDK/module, and install VRCFaceTracking first')
class ReplayVrcftTests(unittest.TestCase):
    def test_changing_gaze_and_model_predicted_intermediate_openness(self):
        with tempfile.TemporaryDirectory(prefix='srl-eye-vrcft-') as directory:
            verify(run_trial(Path(directory)))


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['--report']:
        with tempfile.TemporaryDirectory(prefix='srl-eye-vrcft-') as directory:
            report = run_trial(Path(directory))
        verify(report)
        binaries = [EXE, MODULE, MODULE.with_name('libSRanipal.so'), APPLICATION / 'VRCFaceTracking.ModuleProcess']
        print(json.dumps({
            'scope': 'Synthetic stereo images and wearable events through the Rust replay producer, SDK frame files and VRCFaceTracking.ModuleProcess in a temporary runtime.',
            'hardware_tested': False,
            'match_method': 'All eight unified eye values match a fresh SDK sample. Each synthetic gaze identifies one SDK sequence and source-derived timestamp. Unified replies do not carry the SDK timestamp.',
            'command': 'PYTHONPATH=src:tests .venv/bin/python tests/test_rust_eye_replay_vrcft.py --report',
            'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in binaries},
            'trial': report,
        }, indent=2))
    else:
        unittest.main()
