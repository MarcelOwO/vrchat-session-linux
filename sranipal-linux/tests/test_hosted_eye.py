"""Hosted eye numerical ownership without devices, model calls or sockets."""
from dataclasses import FrozenInstanceError
import struct
import unittest
from unittest.mock import patch

import numpy as np

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_postprocess import EyePostprocessor
from sranipal_linux.frames import Verbose
from sranipal_linux.gaze_filter import GazeSensitivity, GazeSmoother
from sranipal_linux.hosted_eye import HostedEyeModules
from sranipal_linux.runtime_protocol import ModuleCommand as Command


def sample(sequence, x=0.):
    verbose = Verbose()
    for eye in (verbose.left, verbose.right, verbose.combined.eye):
        eye.validity = 9
        eye.origin_mm.x = x
        eye.direction.z = 1
    verbose.left.openness, verbose.right.openness = .25, .75
    return HtcCallbackSample(sequence, sequence * 8, bytes(verbose))


class HostedEyeTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_000_000_000
        self.engine = HostedEyeModules(clock_ns=lambda: self.now)
        self.states = {}
        self.handles = {}
        self.next_handle = 0
        self.raw = np.array([.95, .4, .6, .2, .3], dtype=np.float32)

    def create(self, kind, *, initialized=True, running=False):
        handle = self.next_handle
        self.next_handle += 1
        self.engine.create(kind, handle)
        self.handles[kind], self.states[kind] = handle, 0
        if initialized:
            self.command(kind, Command.INITIALIZE, 1)
        if running:
            self.command(kind, Command.START, 2)
        return handle

    def command(self, kind, command, after):
        self.engine.command(command, kind, self.handles[kind], self.states[kind], after)
        if command == Command.DESTROY:
            del self.states[kind]
            del self.handles[kind]
        else:
            self.states[kind] = after

    def pair(self, *, running=True, legacy=False):
        self.create(11, running=True)
        for kind in ((12, 14) if legacy else (14,)):
            self.create(kind, running=running)
            self.engine.link(self.handles[11], self.handles[kind], True)

    def feed(self, sequence, *, x=0., raw=True, image=True):
        self.engine.feed(sample(sequence, x), bytes([sequence & 255]) * 20000 if image else None,
                         self.raw if raw else None, sequence=sequence, timestamp_ms=sequence * 8,
                         gaze_time=sequence * .01, published_ns=sequence * 1_000_000)

    def history(self, kind):
        return bytes(self.engine._modules[kind].processor.memory)

    def sequence(self, kind):
        frame = self.engine.read(kind)
        return struct.unpack('<i', frame.fields[1 if kind == 11 else 2])[0]

    def test_snapshots_copy_inputs_and_bundle_coherent_module_fields(self):
        self.pair(legacy=True)
        image = bytearray([77] * 20000)
        raw = self.raw.copy()
        measurement = sample(4)
        before = measurement.verbose_bytes
        self.engine.feed(measurement, image, raw, sequence=-2147483648, timestamp_ms=-1,
                         gaze_time=.1, published_ns=123)
        bundle = self.engine.read_bundle()
        self.assertEqual(set(bundle), {11, 12, 14})
        self.assertEqual(tuple(map(len, bundle[11].fields)), (20000, 4, 4, 200))
        self.assertEqual(tuple(map(len, bundle[12].fields)), (24, 20000, 4, 4))
        self.assertEqual(tuple(map(len, bundle[14].fields)), (120, 20000, 4, 4))
        for kind in (12, 14):
            self.assertEqual(bundle[kind].fields[1:], (bundle[11].fields[0], *bundle[11].fields[1:3]))
        image[:] = bytes(20000)
        raw[:] = 0
        self.assertEqual(bundle[11].fields[0], bytes([77]) * 20000)
        self.assertEqual(measurement.verbose_bytes, before)
        self.assertEqual({snapshot.published_monotonic_ns for snapshot in bundle.values()}, {123})
        self.assertEqual(len({snapshot.identity for snapshot in bundle.values()}), 3)
        self.assertIs(self.engine.read(14), bundle[14])
        with self.assertRaises(FrozenInstanceError):
            bundle[14].identity = 12

    def test_staggered_versions_have_independent_histories_and_start_uses_pending_input(self):
        self.pair(running=False, legacy=True)
        self.command(12, Command.START, 2)
        initial = self.history(14)
        for sequence in range(1, 31):
            self.feed(sequence)
        self.assertEqual(self.history(14), initial)
        self.assertNotEqual(self.history(12), initial)
        self.assertIsNone(self.engine.read(14))
        self.command(14, Command.START, 2)
        self.assertEqual(self.sequence(14), 29)
        self.assertEqual(self.engine.read(14).published_monotonic_ns, self.now)
        reference = EyePostprocessor()
        reference.step(self.raw, left_origin_valid=True, right_origin_valid=True)
        self.assertEqual(self.history(14), bytes(reference.memory))
        self.assertIsNot(self.engine._modules[12].processor.memory, self.engine._modules[14].processor.memory)
        self.feed(31)
        self.assertEqual((self.sequence(12), self.sequence(14)), (31, 30))
        self.assertNotEqual(self.history(12), self.history(14))

    def test_stop_retains_history_snapshot_and_only_two_latest_inputs(self):
        self.pair()
        self.feed(1)
        snapshot, history = self.engine.read(14), self.history(14)
        self.command(14, Command.STOP, 3)
        for sequence in range(2, 8):
            self.feed(sequence)
        self.assertIs(self.engine.read(14), snapshot)
        self.assertEqual(self.history(14), history)
        self.assertEqual(len(self.engine._modules[14].pending), 2)
        self.command(14, Command.START, 2)
        self.assertEqual(self.sequence(14), 6)
        after = self.history(14)
        self.command(14, Command.START, 2)  # Another owner is not another worker step.
        self.assertEqual(self.history(14), after)
        self.assertEqual(self.sequence(14), 6)
        self.feed(8)
        self.assertEqual(self.sequence(14), 7)

    def test_stopped_camera_and_unlinked_feeds_do_not_drain_pending_input(self):
        for stop_camera in (True, False):
            with self.subTest(stop_camera=stop_camera):
                self.setUp()
                self.pair(running=False)
                self.feed(1)
                self.feed(2)
                self.command(14, Command.START, 2)
                self.assertEqual(self.sequence(14), 1)
                history = self.history(14)
                if stop_camera:
                    self.command(11, Command.STOP, 3)
                else:
                    self.engine.link(self.handles[11], self.handles[14], False)
                self.feed(3)
                self.feed(4)
                self.assertEqual(self.history(14), history)
                self.assertEqual(self.sequence(14), 1)
                self.assertEqual(len(self.engine._modules[14].pending), 1)
                self.command(14, Command.STOP, 3)
                self.command(14, Command.START, 2)
                self.assertEqual(self.sequence(14), 2)

    def test_actual_initialize_resets_numerics_but_stop_start_and_repeat_initialize_do_not(self):
        self.pair(running=False)
        original = self.engine._modules[14].processor
        self.command(14, Command.INITIALIZE, 1)
        self.assertIs(self.engine._modules[14].processor, original)
        self.command(14, Command.START, 2)
        for sequence in range(1, 25):
            self.feed(sequence)
        saved = self.history(14)
        self.command(14, Command.STOP, 3)
        self.command(14, Command.START, 2)
        self.assertEqual(self.history(14), saved)
        self.command(14, Command.STOP, 3)
        self.command(14, Command.RELEASE, 4)
        self.assertIsNone(self.engine.read(14))
        self.assertEqual(self.history(14), saved)
        self.engine.set_bypass(14, True)
        self.command(14, Command.INITIALIZE, 1)
        self.assertIsNot(self.engine._modules[14].processor, original)
        self.assertEqual(self.history(14), bytes(EyePostprocessor().memory))
        self.assertTrue(self.engine._modules[14].bypass)
        self.assertIn((self.handles[11], self.handles[14]), self.engine._links)
        self.command(14, Command.DESTROY, None)
        self.assertIsNone(self.engine.read(14))
        self.create(14)
        self.assertFalse(self.engine._modules[14].bypass)
        self.assertFalse(self.engine._links)

    def test_camera_filter_history_survives_lifecycle_but_new_camera_starts_bypassed(self):
        self.create(11, running=True)
        self.engine.set_sensitivity(.2)
        reference = GazeSmoother(GazeSensitivity())
        reference.set_sensitivity(.2)
        def compare(sequence, x):
            self.feed(sequence, x=x, raw=False, image=False)
            expected = reference.apply(sample(sequence, x).verbose, sequence * .01)
            self.assertEqual(self.engine.read(11).fields[3], bytes(expected))
        compare(1, 0.)
        compare(2, 1.)
        self.assertLess(Verbose.from_buffer_copy(self.engine.read(11).fields[3]).left.origin_mm.x, 1.)
        self.command(11, Command.STOP, 3)
        snapshot = self.engine.read(11)
        self.feed(3, x=100., raw=False, image=False)
        self.assertIs(self.engine.read(11), snapshot)
        self.command(11, Command.RELEASE, 4)
        self.command(11, Command.INITIALIZE, 1)
        self.command(11, Command.START, 2)
        compare(4, 2.)
        previous_identity = self.engine.read(11).identity
        self.command(11, Command.DESTROY, None)
        self.create(11, running=True)
        self.assertEqual(self.engine.get_sensitivity(), .2)
        self.feed(5, x=10., raw=False, image=False)
        self.assertEqual(Verbose.from_buffer_copy(self.engine.read(11).fields[3]).left.origin_mm.x, 10.)
        self.assertGreater(self.engine.read(11).identity, previous_identity)
        self.engine.reset()
        self.assertEqual(self.engine.get_sensitivity(), .2)
        self.assertEqual(self.engine.read_bundle(), {})

    def test_bypass_freezes_numerics_uses_source_slots_and_emits_no_status(self):
        self.pair(legacy=True)
        for sequence in range(1, 26):
            self.feed(sequence)
        prior = {kind: (self.history(kind), self.engine._modules[kind].values) for kind in (12, 14)}
        self.engine.drain_status()
        for kind in (12, 14):
            self.engine.set_bypass(kind, True)
        self.assertTrue(self.engine.needs_raw())  # Preserve queued raw for later bypass changes.
        self.feed(26)
        for kind in (12, 14):
            self.assertEqual(self.history(kind), prior[kind][0])
            values = struct.unpack('<6f' if kind == 12 else '<30f', self.engine.read(kind).fields[0])
            self.assertEqual(values[:3], (0., .25, .75))
            self.assertEqual(values[3:], prior[kind][1][3:])
        self.assertEqual(self.engine.drain_status(), ())

    def test_status_is_fresh_drained_and_keeps_generation_across_numerical_reinitialization(self):
        self.pair(legacy=True)
        self.feed(1)
        rows = self.engine.drain_status()
        self.assertEqual(len(rows), 2)
        generation = rows[1][2]
        self.assertIsNotNone(rows[0][0])
        self.assertIsNotNone(rows[1][1])
        self.assertEqual(self.engine.drain_status(), ())
        self.feed(2)
        self.command(14, Command.STOP, 3)
        self.command(14, Command.RELEASE, 4)
        self.command(14, Command.INITIALIZE, 1)
        remaining = self.engine.drain_status()
        self.assertEqual(len(remaining), 1)
        self.assertIsNotNone(remaining[0][0])
        self.command(14, Command.START, 2)
        self.feed(3)
        self.assertEqual(self.engine.drain_status()[-1][2], generation)
        self.command(14, Command.DESTROY, None)
        self.create(14, running=True)
        self.engine.link(self.handles[11], self.handles[14], True)
        self.feed(4)
        self.assertGreater(self.engine.drain_status()[-1][2], generation)

    def test_wearable_camera_and_missing_raw_race_do_not_fabricate_prediction(self):
        self.create(11, running=True)
        self.feed(1, image=False, raw=False)
        self.assertEqual(self.engine.read(11).fields[0], b'')
        self.assertFalse(self.engine.needs_raw())
        self.create(14, running=True)
        self.engine.link(self.handles[11], self.handles[14], True)
        history = self.history(14)
        self.feed(2, raw=False)
        self.assertEqual(self.sequence(11), 2)
        self.assertIsNone(self.engine.read(14))
        self.assertEqual(self.history(14), history)
        self.assertEqual(self.engine.missing_raw_inputs, 1)
        self.assertFalse(self.engine._modules[14].pending)
        self.feed(3)
        self.assertEqual(self.sequence(14), 3)

    def test_numerical_failure_preserves_output_history_input_and_other_modules_advance(self):
        self.pair(legacy=True)
        self.feed(1)
        snapshot, history = self.engine.read(14), self.history(14)
        self.engine.drain_status()
        processor = self.engine._modules[14].processor
        def fail(*args, **kwargs):
            processor.memory[0] = 99
            raise ArithmeticError('test numerical failure')
        with patch.object(processor, 'step', side_effect=fail):
            self.feed(2)
        self.assertEqual((self.sequence(11), self.sequence(12)), (2, 2))
        self.assertIs(self.engine.read(14), snapshot)
        self.assertEqual(self.history(14), history)
        self.assertEqual(len(self.engine._modules[14].pending), 1)
        self.assertEqual(self.engine.processing_errors[14], 1)
        self.assertIn('numerical failure', self.engine.last_processing_error[14])
        self.assertEqual(len(self.engine.drain_status()), 1)
        self.feed(3)
        self.assertEqual(self.sequence(14), 2)
        self.assertNotEqual(self.history(14), history)

    def test_start_failure_remains_acknowledged_and_interrupt_restores_history(self):
        self.pair(running=False)
        self.feed(1)
        processor = self.engine._modules[14].processor
        history = self.history(14)
        with patch.object(processor, 'step', side_effect=RuntimeError('pending failure')):
            self.command(14, Command.START, 2)
        self.assertEqual(self.engine._modules[14].state, 2)
        self.assertEqual(self.history(14), history)
        self.assertEqual(self.engine.processing_errors[14], 1)
        def interrupt(*args, **kwargs):
            processor.memory[0] = 99
            raise KeyboardInterrupt()
        with patch.object(processor, 'step', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.feed(2)
        self.assertEqual(self.history(14), history)

    def test_invalid_input_does_not_commit_camera_or_prediction(self):
        self.pair()
        self.feed(1)
        prior = self.engine.read_bundle()
        history = self.history(14)
        for options in ({'sequence': True}, {'image_bytes': b'bad'}, {'raw': [float('nan')] * 5},
                        {'gaze_time': 0.}, {'published_ns': -1}):
            parameters = dict(measurement=sample(2), image_bytes=bytes(20000), raw=self.raw,
                              sequence=2, timestamp_ms=16, gaze_time=.02, published_ns=2_000_000)
            parameters.update(options)
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.engine.feed(**parameters)
            self.assertEqual(self.engine.read_bundle(), prior)
            self.assertEqual(self.history(14), history)
        with self.assertRaises(ValueError):
            self.engine.set_sensitivity(2.)
        self.assertEqual(self.engine.get_sensitivity(), .007)


if __name__ == '__main__':
    unittest.main()
