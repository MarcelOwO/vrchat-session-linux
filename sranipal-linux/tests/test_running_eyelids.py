import importlib.util
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from sranipal_linux import eyelid_validation
from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.frames import EYE_IMAGE_END, EyeDataV2, publish
from sranipal_linux.live_readout import LiveFrame


spec = importlib.util.spec_from_file_location('headset_test', Path(__file__).resolve().parents[1] / 'tools/headset_test.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def sample(sequence, left, right, *, tick=None, source='camera'):
    data = EyeDataV2()
    data.frame_sequence = sequence
    data.timestamp = sequence
    for value, eye in ((left, data.verbose.left), (right, data.verbose.right)):
        if value is not None:
            eye.validity = 8
            eye.openness = value
    tick = sequence if tick is None else tick
    return LiveFrame('eye', tick * 50_000_000, 0, data, source != 'sdk-only', (1, tick, tick),
                     wearable_only=source == 'wearable-only')


class RunningEyelidTests(unittest.TestCase):
    def test_bilateral_hold_needs_overlapping_fresh_samples(self):
        for fault in ('none', 'alternating', 'invalid', 'duplicate', 'gap', 'sequence-restart', 'source-change'):
            with self.subTest(fault=fault):
                trial = runner.EyelidTrial()
                for tick in range(28):
                    left = right = .5 if 1 <= tick <= 24 else 0. if tick == 25 else 1.
                    sequence = tick
                    source = 'camera'
                    if fault == 'alternating':
                        if tick <= 12:
                            left = 1.
                        else:
                            right = 0. if tick == 25 else 1.
                    if fault == 'invalid' and tick % 8 == 0:
                        left = None
                    if fault == 'duplicate' and 1 <= tick <= 24:
                        sequence = 1
                    if fault == 'gap' and tick in (8, 16, 24):
                        trial.observe(None)
                    if fault == 'sequence-restart':
                        sequence = tick % 8
                    if fault == 'source-change' and tick // 8 % 2:
                        source = 'wearable-only'
                    trial.observe(sample(sequence, left, right, tick=tick, source=source))
                self.assertEqual(trial.half_open_passed(), fault == 'none')
                if fault == 'alternating':
                    for stats in trial.expressions.values():
                        self.assertGreaterEqual(stats.longest_intermediate_ns, 500_000_000)
                if fault == 'duplicate':
                    self.assertEqual(trial.samples_by_source['camera'], 5)

    def test_invalid_and_out_of_range_values_cannot_complete_blinks(self):
        for invalid in (None, -1., 1.5, float('nan')):
            with self.subTest(invalid=invalid):
                trial = runner.EyelidTrial()
                for tick, (left, right) in enumerate([(1., 1.), (0., invalid), (1., 1.)]):
                    trial.observe(sample(tick, left, right))
                self.assertEqual(trial.expressions['left'].cycles, 1)
                self.assertEqual(trial.expressions['right'].cycles, 0)

    def test_public_getter_repeating_an_old_sdk_record_stops_being_fresh(self):
        trial = runner.EyelidTrial()
        for tick in range(30):
            seq = min(tick, 16)
            value = 1. if seq == 0 or seq == 16 else 0. if seq == 15 else .5
            trial.observe(sample(seq, value, value, tick=tick), source='public-sdk')
        self.assertTrue(trial.half_open_passed())
        self.assertFalse(trial.available)
        self.assertEqual(trial.samples_by_source['public-sdk'], 17)
        trial.observe(sample(17, 1., 1., tick=30), source='public-sdk')
        self.assertTrue(trial.available)
        self.assertFalse(trial.half_open_passed())

    def test_signed_sequence_wrap_stays_in_the_same_trial(self):
        trial = runner.EyelidTrial()
        for tick, seq in enumerate((2**31 - 1, -(2**31), -(2**31) + 1)):
            trial.observe(sample(seq, .5, .5, tick=tick))
        self.assertEqual(trial.segments, 1)
        self.assertEqual(trial.samples_by_source['camera'], 3)

    def test_cli_observes_an_active_writer_and_leaves_its_frame_intact(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            kwargs = dict(side_effect=AssertionError('passive observation touched hardware or launched a service'))
            with FrameLease(('eye',), directory=directory), patch.object(runner, 'discover_eye_usb', **kwargs), patch.object(
                    runner, 'discover_facial_cameras', **kwargs), patch.object(runner.subprocess, 'Popen', **kwargs):
                complete = threading.Event()
                ready = threading.Event()
                def write():
                    tick = 0
                    while not complete.is_set():
                        value = 1. if tick < 10 or tick >= 85 else 0. if tick >= 78 else .5
                        data = sample(tick, value, value).data
                        publish(data, directory=directory, eye_aux=bytes(EYE_IMAGE_END))
                        ready.set()
                        complete.wait(.01)
                        tick += 1
                producer = threading.Thread(target=write)
                producer.start()
                try:
                    self.assertTrue(ready.wait(1))
                    out = io.StringIO()
                    with redirect_stdout(out), redirect_stderr(io.StringIO()):
                        self.assertEqual(runner.main(['--observe-eyelids', '--duration', '2']), 0)
                    report = json.loads(out.getvalue())
                    self.assertTrue(report['half_open_check_passed'])
                    self.assertGreaterEqual(report['longest_binocular_intermediate_ms'], 500)
                    self.assertEqual(report['last_source'], 'camera')
                    self.assertEqual(report['observed_segments'], 1)
                    self.assertTrue((Path(directory) / 'eye.frame').exists())
                finally:
                    complete.set()
                    producer.join()

    def test_passive_wearable_stream_cannot_qualify_as_camera_output(self):
        now = 0
        def read(kind):
            nonlocal now
            tick = now
            now += 1
            value = (1. if tick <= 1 or tick > 15 else 0. if tick >= 14 else .5)
            return sample(tick, value, value, source='wearable-only')
        with patch.object(eyelid_validation, 'read_live_frame', read), patch.object(eyelid_validation, 'time') as clock, redirect_stderr(io.StringIO()):
            clock.monotonic.side_effect = lambda: now * .05
            result = runner.observe_running_eyelids(2)
        self.assertGreaterEqual(result['longest_binocular_intermediate_ms'], 500)
        self.assertIsNone(result['expressions_by_eye']['left']['expression_spans'])
        self.assertFalse(result['capture_passed'])
