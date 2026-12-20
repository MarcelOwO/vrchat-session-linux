"""Hosted facial lifetimes with synthetic raw results and no model or I/O."""
from dataclasses import FrozenInstanceError
import struct
import unittest
from unittest.mock import patch

import numpy as np

from sranipal_linux.hosted_facial import HostedFacialModules
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
from sranipal_linux.runtime_protocol import ModuleCommand as Command


def raw_sample(index):
    values = np.asarray([.45 + .12 * np.sin(index * .07 + slot * .3)
                         for slot in range(30)], dtype=np.float32)
    values[0], values[2] = .95, .8
    return values


class HostedFacialTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_000_000_000
        self.engine = HostedFacialModules(clock_ns=lambda: self.now)
        self.handles, self.states = {}, {}
        self.next_handle = 0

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

    def pair(self, *, running=True):
        self.create(9, running=True)
        for kind in (10, 15):
            self.create(kind, running=running)
            self.engine.link(self.handles[9], self.handles[kind], True)

    def feed(self, index):
        self.engine.feed(bytes([index & 255]) * 320000, raw_sample(index),
                         timestamp_ms=index * 16, published_ns=index * 1_000_000)

    def processor(self, kind):
        return self.engine._modules[kind].processor

    def sequence(self, kind):
        return struct.unpack('<I', self.engine.read(kind).fields[1 if kind == 9 else 2])[0]

    def assert_reference(self, kind, reference, values):
        self.assertEqual(bytes(self.processor(kind).memory), bytes(reference.memory))
        np.testing.assert_array_equal(self.processor(kind).output, reference.output)
        self.assertEqual(self.engine.read(kind).fields[0], np.asarray(values, dtype='<f4').tobytes())

    def test_snapshots_have_exact_fields_and_copy_mutable_inputs(self):
        self.pair()
        image = bytearray([77]) * 320000
        raw = raw_sample(1)
        self.engine.feed(memoryview(image), raw, timestamp_ms=-1, published_ns=123)
        bundle = self.engine.read_bundle()
        self.assertEqual(set(bundle), {9, 10, 15})
        self.assertEqual(tuple(map(len, bundle[9].fields)), (320000, 4, 4))
        self.assertEqual(tuple(map(len, bundle[10].fields)), (108, 320000, 4, 4))
        self.assertEqual(tuple(map(len, bundle[15].fields)), (240, 320000, 4, 4))
        for kind in (10, 15):
            self.assertEqual(bundle[kind].fields[1:], bundle[9].fields)
        image[:] = bytes(320000)
        raw[:] = 0
        self.assertEqual(bundle[9].fields[0], bytes([77]) * 320000)
        self.assertEqual(struct.unpack('<i', bundle[9].fields[2])[0], -1)
        self.assertEqual({row.published_monotonic_ns for row in bundle.values()}, {123})
        self.assertEqual(len({row.identity for row in bundle.values()}), 3)
        self.assertIs(self.engine.read(15), bundle[15])
        with self.assertRaises(FrozenInstanceError):
            bundle[15].identity = 10
        bundle.clear()
        self.assertEqual(len(self.engine.read_bundle()), 3)

    def test_staggered_versions_match_independent_numerical_references(self):
        self.pair(running=False)
        self.command(10, Command.START, 2)
        legacy, modern = LipPostprocessorV1(), LipPostprocessor()
        fresh_modern = bytes(self.processor(15).memory)
        for index in range(1, 181):
            self.feed(index)
            expected_legacy = legacy.step(raw_sample(index))
        self.assert_reference(10, legacy, expected_legacy)
        self.assertEqual(bytes(self.processor(15).memory), fresh_modern)
        self.assertIsNone(self.engine.read(15))
        self.command(15, Command.START, 2)
        self.assert_reference(15, modern, modern.step(raw_sample(179)))
        self.assertEqual(self.sequence(15), 179)
        self.assertEqual(self.engine.read(15).published_monotonic_ns, self.now)
        self.feed(181)
        self.assert_reference(10, legacy, legacy.step(raw_sample(181)))
        self.assert_reference(15, modern, modern.step(raw_sample(180)))
        self.assertEqual((self.sequence(10), self.sequence(15)), (181, 180))
        self.assertIsNot(self.processor(10).memory, self.processor(15).memory)
        self.assertTrue(np.any(np.frombuffer(self.engine.read(10).fields[0], dtype='<f4') != 0))

    def test_stop_freezes_history_and_retains_only_two_latest_inputs(self):
        self.pair()
        references = {10: LipPostprocessorV1(), 15: LipPostprocessor()}
        for index in range(1, 36):
            self.feed(index)
            for reference in references.values():
                reference.step(raw_sample(index))
        prior = self.engine.read_bundle()
        histories = {kind: bytes(self.processor(kind).memory) for kind in references}
        for kind in references:
            self.command(kind, Command.STOP, 3)
        for index in range(36, 66):
            self.feed(index)
        for kind, reference in references.items():
            self.assertIs(self.engine.read(kind), prior[kind])
            self.assertEqual(bytes(self.processor(kind).memory), histories[kind])
            self.assertEqual(len(self.engine._modules[kind].pending), 2)
            self.command(kind, Command.START, 2)
            self.assert_reference(kind, reference, reference.step(raw_sample(64)))
            self.assertEqual(self.sequence(kind), 64)
            snapshot = self.engine.read(kind)
            self.command(kind, Command.START, 2)
            self.assertIs(self.engine.read(kind), snapshot)
            self.assertEqual(len(self.engine._modules[kind].pending), 1)
        self.feed(66)
        for kind, reference in references.items():
            self.assert_reference(kind, reference, reference.step(raw_sample(65)))
            self.assertEqual(self.sequence(kind), 65)

    def test_unlinked_or_stopped_camera_feeds_do_not_drain_retained_inputs(self):
        for stop_camera in (True, False):
            with self.subTest(stop_camera=stop_camera):
                self.setUp()
                self.pair(running=False)
                self.feed(1)
                self.feed(2)
                for kind in (10, 15):
                    self.command(kind, Command.START, 2)
                prior = self.engine.read_bundle()
                if stop_camera:
                    self.command(9, Command.STOP, 3)
                else:
                    for kind in (10, 15):
                        self.engine.link(self.handles[9], self.handles[kind], False)
                self.feed(3)
                self.feed(4)
                for kind in (10, 15):
                    self.assertIs(self.engine.read(kind), prior[kind])
                    self.assertEqual(self.sequence(kind), 1)
                    self.assertEqual(len(self.engine._modules[kind].pending), 1)
                    self.command(kind, Command.STOP, 3)
                    self.command(kind, Command.START, 2)
                    self.assertEqual(self.sequence(kind), 2)

    def test_release_initialize_preserve_constructor_histories_and_pending_inputs(self):
        self.pair()
        references = {10: LipPostprocessorV1(), 15: LipPostprocessor()}
        processors = {kind: self.processor(kind) for kind in references}
        for index in range(1, 181):
            self.feed(index)
            for reference in references.values():
                reference.step(raw_sample(index))
        for kind, reference in references.items():
            previous = self.engine.read(kind)
            self.command(kind, Command.INITIALIZE, 2)
            self.assertIs(self.engine.read(kind), previous)
            self.command(kind, Command.STOP, 3)
            self.command(kind, Command.START, 2)
            self.assertEqual(bytes(self.processor(kind).memory), bytes(reference.memory))
            self.command(kind, Command.STOP, 3)
            self.command(kind, Command.RELEASE, 4)
            self.assertIsNone(self.engine.read(kind))
        self.feed(181)
        self.feed(182)
        for kind, reference in references.items():
            self.command(kind, Command.INITIALIZE, 1)
            self.assertIs(self.processor(kind), processors[kind])
            self.assertEqual(bytes(self.processor(kind).memory), bytes(reference.memory))
            np.testing.assert_array_equal(self.processor(kind).output, reference.output)
            self.assertIsNone(self.engine.read(kind))
            self.assertEqual(len(self.engine._modules[kind].pending), 2)
            self.command(kind, Command.START, 2)
            self.assert_reference(kind, reference, reference.step(raw_sample(181)))
            self.assertEqual(self.sequence(kind), 181)

    def test_destroy_creates_fresh_predictors_without_previous_links_or_inputs(self):
        self.pair()
        for index in range(1, 41):
            self.feed(index)
        for kind, factory in ((10, LipPostprocessorV1), (15, LipPostprocessor)):
            with self.subTest(kind=kind):
                previous = self.processor(kind)
                identity = self.engine.read(kind).identity
                self.command(kind, Command.DESTROY, None)
                self.assertIsNone(self.engine.read(kind))
                self.create(kind, initialized=False)
                reference = factory()
                self.assertIsNot(self.processor(kind), previous)
                self.assertEqual(bytes(self.processor(kind).memory), bytes(reference.memory))
                self.assertFalse(self.engine._modules[kind].pending)
                self.command(kind, Command.INITIALIZE, 1)
                self.command(kind, Command.START, 2)
                self.feed(41)
                self.assertIsNone(self.engine.read(kind))
                self.engine.link(self.handles[9], self.handles[kind], True)
                self.feed(42)
                self.assert_reference(kind, reference, reference.step(raw_sample(42)))
                self.assertGreater(self.engine.read(kind).identity, identity)

    def test_camera_counter_lifetime_wrap_and_reset(self):
        self.create(9, running=True)
        self.feed(100)
        self.assertEqual(self.sequence(9), 1)
        self.command(9, Command.STOP, 3)
        snapshot = self.engine.read(9)
        self.feed(101)
        self.assertIs(self.engine.read(9), snapshot)
        self.command(9, Command.RELEASE, 4)
        self.assertIsNone(self.engine.read(9))
        self.command(9, Command.INITIALIZE, 1)
        self.command(9, Command.START, 2)
        self.feed(102)
        self.assertEqual(self.sequence(9), 2)
        self.engine._modules[9].sequence = 0x7ffffffe
        self.feed(103)
        self.assertEqual(self.sequence(9), 0x7fffffff)
        self.feed(104)
        self.assertEqual(struct.unpack('<i', self.engine.read(9).fields[1])[0], -2147483648)
        self.engine._modules[9].sequence = 0xffffffff
        self.feed(105)
        self.assertEqual(self.sequence(9), 0)
        identity = self.engine.read(9).identity
        self.command(9, Command.DESTROY, None)
        self.create(9, running=True)
        self.feed(106)
        self.assertEqual(self.sequence(9), 1)
        self.assertGreater(self.engine.read(9).identity, identity)
        identity = self.engine.read(9).identity
        self.engine.reset()
        self.assertEqual(self.engine.read_bundle(), {})
        self.assertFalse(self.engine._links)
        self.assertFalse(self.engine._handles)
        self.create(9, running=True)
        self.feed(107)
        self.assertEqual(self.sequence(9), 1)
        self.assertGreater(self.engine.read(9).identity, identity)

    def test_queued_raw_is_copied_and_camera_destruction_does_not_mutate_pending_input(self):
        self.pair(running=False)
        image = bytearray([92]) * 320000
        raw = raw_sample(7)
        self.engine.feed(image, raw, timestamp_ms=112, published_ns=123)
        image[:] = bytes(320000)
        raw[:] = 0
        self.command(9, Command.DESTROY, None)
        self.assertFalse(self.engine._links)
        for kind, reference in ((10, LipPostprocessorV1()), (15, LipPostprocessor())):
            self.command(kind, Command.START, 2)
            self.assert_reference(kind, reference, reference.step(raw_sample(7)))
            self.assertEqual(self.engine.read(kind).fields[1], bytes([92]) * 320000)
            self.assertEqual(self.sequence(kind), 1)

    def test_invalid_input_does_not_commit_camera_counter_history_or_queues(self):
        self.pair()
        self.feed(1)
        prior = self.engine.read_bundle()
        histories = {kind: bytes(self.processor(kind).memory) for kind in (10, 15)}
        for override in ({'image_bytes': b'bad'}, {'image_bytes': None},
                         {'raw': [float('nan')] * 30}, {'raw': [float('inf')] * 30},
                         {'raw': [-1.] * 30}, {'raw': [0.] * 29},
                         {'raw': np.zeros((1, 30))}, {'timestamp_ms': True},
                         {'timestamp_ms': 2 ** 31}, {'published_ns': -1},
                         {'published_ns': True}):
            arguments = dict(image_bytes=bytes(320000), raw=raw_sample(2),
                             timestamp_ms=32, published_ns=2_000_000)
            arguments.update(override)
            with self.subTest(override=override), self.assertRaises((ValueError, TypeError)):
                self.engine.feed(**arguments)
            self.assertEqual(self.engine.read_bundle(), prior)
            self.assertEqual(self.engine._modules[9].sequence, 1)
            for kind in (10, 15):
                self.assertEqual(bytes(self.processor(kind).memory), histories[kind])
                self.assertFalse(self.engine._modules[kind].pending)

    def test_numerical_failure_restores_memory_output_and_retains_input(self):
        for failed_kind in (10, 15):
            with self.subTest(failed_kind=failed_kind):
                self.setUp()
                self.pair()
                for index in range(1, 31):
                    self.feed(index)
                processor = self.processor(failed_kind)
                memory, output = bytes(processor.memory), processor.output.copy()
                snapshot = self.engine.read(failed_kind)
                def fail(raw):
                    processor.memory[0] = 99
                    processor.output[:] = 99
                    raise ArithmeticError('synthetic numerical failure')
                with patch.object(processor, 'step', side_effect=fail):
                    self.feed(31)
                self.assertIs(self.engine.read(failed_kind), snapshot)
                self.assertEqual(bytes(processor.memory), memory)
                np.testing.assert_array_equal(processor.output, output)
                self.assertEqual(self.engine.processing_errors[failed_kind], 1)
                self.assertIn('numerical failure', self.engine.last_processing_error[failed_kind])
                self.assertEqual(len(self.engine._modules[failed_kind].pending), 1)
                self.assertEqual(self.sequence(9), 31)
                self.assertEqual(self.sequence(15 if failed_kind == 10 else 10), 31)
                self.feed(32)
                self.assertEqual(self.sequence(failed_kind), 31)
                self.assertNotEqual(bytes(processor.memory), memory)

    def test_invalid_numerical_output_rolls_back_and_interrupt_is_not_swallowed(self):
        self.pair(running=False)
        self.feed(1)
        for kind in (10, 15):
            processor = self.processor(kind)
            memory, output = bytes(processor.memory), processor.output.copy()
            def bad_output(raw):
                processor.memory[0] = 99
                processor.output[:] = 99
                return [float('nan')] * (27 if kind == 10 else 60)
            with patch.object(processor, 'step', side_effect=bad_output):
                self.command(kind, Command.START, 2)
            self.assertEqual(self.engine._modules[kind].state, 2)
            self.assertEqual(self.engine.processing_errors[kind], 1)
            self.assertIsNone(self.engine.read(kind))
            self.assertEqual(bytes(processor.memory), memory)
            np.testing.assert_array_equal(processor.output, output)
            self.assertEqual(len(self.engine._modules[kind].pending), 1)
        processor = self.processor(10)
        memory, output = bytes(processor.memory), processor.output.copy()
        def interrupt(raw):
            processor.memory[0] = 99
            processor.output[:] = 99
            raise KeyboardInterrupt()
        with patch.object(processor, 'step', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.feed(2)
        self.assertEqual(bytes(processor.memory), memory)
        np.testing.assert_array_equal(processor.output, output)
        self.assertEqual(self.engine.processing_errors[10], 1)

    def test_invalid_identities_and_registry_state_mismatch_leave_modules_intact(self):
        with self.assertRaises(TypeError):
            HostedFacialModules(clock_ns=123)
        self.create(9)
        self.create(10)
        original = self.processor(10)
        self.engine.create(10, self.handles[10])
        self.assertIs(self.processor(10), original)
        for kind, handle in ((13, 3), (15, self.handles[9]), (10, 99), (15, True), (15, -1)):
            with self.subTest(kind=kind, handle=handle), self.assertRaises(ValueError):
                self.engine.create(kind, handle)
        with self.assertRaises(ValueError):
            self.engine.command(Command.START, 10, self.handles[10], 0, 2)
        with self.assertRaises(ValueError):
            self.engine.command(Command.START, 10, 99, 1, 2)
        with self.assertRaises(ValueError):
            self.engine.command(Command.START, 10, self.handles[10], 1, 99)
        with self.assertRaises(ValueError):
            self.engine.link(self.handles[10], self.handles[9], True)
        with self.assertRaises(ValueError):
            self.engine.link(self.handles[9], self.handles[10], 1)
        self.assertEqual(self.engine._modules[10].state, 1)
        self.assertIs(self.processor(10), original)


if __name__ == '__main__':
    unittest.main()
