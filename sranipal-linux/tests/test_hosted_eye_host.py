"""Loopback SDK requests use module-owned eye history over a synthetic producer."""
from contextlib import ExitStack
import os
import select
import socket
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_postprocess import (
    EyePostprocessor, initialize_eye_state, process_before_frown,
)
from sranipal_linux.eye_runtime import EyeRuntime, EyeRuntimeState
from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.frames import EYE_PREDICTION_END, EyeDataV2, Verbose, publish
from sranipal_linux.gaze_filter import GazeSmoother
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand as Command
from test_runtime_global_modules import WireClient


class Session:
    """Already-decoded events; no transport, device discovery or I/O."""

    def __init__(self):
        self.closed = False

    def decode_timed_htc_sample(self, packet):
        return packet.value

    def close(self):
        self.closed = True


class Model:
    def __init__(self):
        self.raw = np.asarray([.95, .2, .7, .3, .6], dtype=np.float32)
        self.calls = 0

    def run(self, _):
        self.calls += 1
        return [self.raw.reshape(1, 5).copy()]


class Reference:
    """Independent sequential numerical histories, without a hosted scheduler."""

    def __init__(self, kind):
        self.kind = kind
        self.modern = EyePostprocessor()
        self.legacy = initialize_eye_state()

    def step(self, raw):
        if self.kind == 12:
            values, _ = process_before_frown(self.legacy, raw, True, True)
            return np.asarray(values[:6], dtype='<f4').tobytes()
        return self.modern.step(raw, left_origin_valid=True,
                                right_origin_valid=True).astype('<f4').tobytes()


class HostedEyeHostTests(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        directory = self.resources.enter_context(tempfile.TemporaryDirectory())
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory))
        self.resources.enter_context(patch('sranipal_linux.eye_tracker.preprocess_image', return_value=None))
        self.published = []
        self.gaze_time = 1.
        self.service = self.make_service()
        self.runtime = self.service.runtime
        self.host = RuntimeHost(self.service)
        self.master, _ = self.host.start(0, 0)
        self.resources.callback(self.host.close)
        self.client = WireClient(self.master, 713)
        self.resources.callback(self.client.close)
        self.assertEqual(self.client.register(), 0)
        self.raw_by_sequence = {}

    def make_service(self):
        tracker = EyeTracker.__new__(EyeTracker)
        tracker.postprocessor = EyePostprocessor()
        tracker.model = Model()
        def publisher(frame, **kwargs):
            self.published.append((bytes(frame), kwargs.get('eye_aux')))
            publish(frame, **kwargs)
        runtime = EyeRuntime(Session(), pipeline=EyePipeline(tracker=tracker),
                             publisher=publisher, publish_eye_image=True,
                             gaze_smoother=GazeSmoother(), gaze_clock=lambda: self.gaze_time)
        self.resources.callback(runtime.close)
        return SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=runtime)

    def create(self, kind, *, start=True):
        status, handle = self.client.create(kind)
        self.assertEqual(status, 0)
        self.assertEqual(self.client.command(Command.INITIALIZE, handle), 0)
        if start:
            self.assertEqual(self.client.command(Command.START, handle), 0)
        return handle

    def prediction(self, kind=14, *, camera=None, start=True):
        camera = self.create(11) if camera is None else camera
        predictor = self.create(kind, start=start)
        self.assertEqual(self.client.request(16, camera, predictor, 1)[0], 0)
        return camera, predictor

    def feed(self, sequence, *, runtime=None, x=None, raw=None):
        runtime = self.runtime if runtime is None else runtime
        raw = np.asarray(raw if raw is not None else
                         [.95, .12 + .1*(sequence % 7), .15 + .12*(sequence % 5), .3, .6],
                         dtype=np.float32)
        runtime.pipeline.tracker.model.raw = raw
        self.raw_by_sequence[sequence] = raw.copy()
        verbose = Verbose()
        for eye in (verbose.left, verbose.right):
            eye.validity = 3
            eye.direction.z = 1.
        verbose.left.origin_mm.x = float(sequence if x is None else x)
        verbose.left.openness = .75
        verbose.right.openness = .25
        sample = HtcCallbackSample(sequence, sequence*8, bytes(verbose))
        self.gaze_time += .01
        return runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x505), value=sample))

    def values(self, predictor, *, sequence=None):
        status, data = self.client.output(predictor, [2, 0], sequence=sequence)
        self.assertEqual(status, 0)
        return struct.unpack_from('<i', data)[0], data[4:]

    def callback(self, handle):
        status, record = self.client.info(handle)
        self.assertEqual(status, 0)
        port, = struct.unpack_from('<H', record, 12)
        peer = self.resources.enter_context(socket.create_connection(('127.0.0.1', port), timeout=2))
        peer.sendall(bytes.fromhex('0053500000210000'))
        self.assertEqual(self.receive_exact(peer, 8), bytes.fromhex('0053500000200000'))
        return peer

    def receive_exact(self, peer, size):
        result = bytearray()
        while len(result) < size:
            chunk = peer.recv(size-len(result))
            self.assertTrue(chunk, 'Callback connection closed before the payload completed')
            result.extend(chunk)
        return bytes(result)

    def receive_frame(self, peer):
        length, = struct.unpack('>Q', self.receive_exact(peer, 8))
        return self.receive_exact(peer, length)

    def test_polling_and_callback_use_hosted_snapshots_instead_of_continuous_file(self):
        for sequence in range(1, 26):
            self.feed(sequence)
        camera, predictor = self.prediction()
        self.assertIsNotNone(self.runtime.hosted_eye)
        self.assertEqual(self.client.output(camera, [1]), (13, b''))
        self.assertEqual(self.client.output(predictor, [0]), (13, b''))
        peer = self.callback(predictor)
        self.assertFalse(select.select([peer], [], [], .03)[0])
        self.feed(30)
        reference = Reference(14)
        expected = reference.step(self.raw_by_sequence[30])
        self.assertEqual(self.values(predictor), (30, expected))
        self.assertNotEqual(expected, self.published[-1][1][-120:])
        callback = self.receive_frame(peer)
        self.assertEqual(callback, expected + bytes(20000) + struct.pack('<ii', 30, 240))
        # A new, valid continuous publication must not replace the SDK module's output.
        poison = EyeDataV2()
        poison.frame_sequence = 999
        publish(poison, eye_aux=bytes(EYE_PREDICTION_END))
        self.assertEqual(self.client.output(camera, [1]), (0, struct.pack('<i', 30)))
        self.assertEqual(self.values(predictor), (30, expected))
        self.assertFalse(select.select([peer], [], [], .03)[0])

    def test_wearable_callback_pads_image_slot_but_image_getter_remains_unavailable(self):
        self.runtime.use_wearable_measurements()
        camera = self.create(11)
        self.assertEqual(self.client.create(14)[0], 1018)
        peer = self.callback(camera)
        verbose = Verbose()
        verbose.left.validity, verbose.left.openness = 8, .25
        sample = HtcCallbackSample(71, 500, bytes(verbose))
        self.runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x505), value=sample))
        callback = self.receive_frame(peer)
        self.assertEqual(callback, bytes(20000)+struct.pack('<ii',71,500)+bytes(verbose))
        self.assertEqual(self.client.output(camera,[0]), (13,b''))
        self.assertEqual(self.client.output(camera,[3]), (0,bytes(verbose)))

    def test_connected_camera_subscribers_receive_bursts_in_order(self):
        camera = self.create(11)
        first, second = self.callback(camera), self.callback(camera)
        sequences = [1, 2, 2, 3, 4, 5, 6, 7]
        for seq in sequences:
            self.feed(seq)
        for peer in (first, second):
            received = [struct.unpack_from('<i', self.receive_frame(peer), 20000)[0] for _ in sequences]
            self.assertEqual(received, sequences)
        # A new subscriber starts at the current snapshot, without replaying
        # the burst from before its handshake.
        late = self.callback(camera)
        self.assertEqual(struct.unpack_from('<i', self.receive_frame(late), 20000)[0], 7)
        self.assertFalse(select.select([late], [], [], .03)[0])

    def test_native_callback_follows_hosted_camera_while_prediction_is_stopped(self):
        import ctypes as C
        from queue import Empty, Queue
        import time
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('Native SDK test library not selected')
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(self.master),
            SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_EYE_ENABLED='1'))
        lib = C.CDLL(library)
        lib.SRanipalLinux_DestroyRuntimeConnection()
        self.resources.callback(lib.SRanipalLinux_DestroyRuntimeConnection)
        self.assertEqual(lib.Initial(2,None),0)
        self.resources.callback(lib.Release,2)
        camera = self.host._module_registry.modules[11]
        predictor = self.host._module_registry.modules[14]
        self.assertEqual(self.client.request(20,predictor,0,0,payload=b'\x01')[0],0)
        samples = Queue()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback(pointer):
            frame = pointer.contents
            samples.put((frame.frame_sequence,frame.verbose.left.openness))
        self.resources.callback(lib.UnregisterEyeDataCallback_v2,callback)
        self.assertEqual(lib.RegisterEyeDataCallback_v2(callback),0)
        sequence = 40
        deadline = time.monotonic()+2
        while time.monotonic() < deadline:
            sequence += 1
            self.feed(sequence)
            try:
                if samples.get(timeout=.03)[1] == .25:
                    break
            except Empty:
                pass
        else:
            self.fail('Native callback did not observe the hosted predictor cache')
        owner_zero = WireClient(self.master,0)
        self.resources.callback(owner_zero.close)
        self.assertEqual(owner_zero.command(Command.STOP,predictor),0)
        while not samples.empty():
            samples.get_nowait()
        sequence += 1
        self.feed(sequence)
        observed = samples.get(timeout=1)
        while observed[0] != sequence:
            observed = samples.get(timeout=1)
        self.assertEqual(observed,(sequence,.25))
        # Polling has a different source contract: its stopped predictor query fails.
        self.assertEqual(lib.GetEyeData_v2(C.byref(EyeDataV2())),-1)
        self.assertEqual(owner_zero.command(Command.STOP,camera),0)
        while not samples.empty():
            samples.get_nowait()
        self.feed(sequence+1)
        with self.assertRaises(Empty):
            samples.get(timeout=.05)

    def test_v1_and_v2_start_with_independent_linked_histories(self):
        camera, legacy = self.prediction(12)
        legacy_reference = Reference(12)
        for sequence in range(1, 26):
            self.feed(sequence)
            expected_legacy = legacy_reference.step(self.raw_by_sequence[sequence])
        modern = self.create(14, start=False)
        self.assertEqual(self.client.request(16, camera, modern, 1)[0], 0)
        self.assertEqual(self.client.output(modern, [0]), (-1, b''))
        self.assertEqual(self.client.command(Command.START, modern), 0)
        self.assertEqual(self.client.output(modern, [0]), (13, b''))
        self.feed(26)
        expected_legacy = legacy_reference.step(self.raw_by_sequence[26])
        expected_modern = Reference(14).step(self.raw_by_sequence[26])
        self.assertEqual(self.values(legacy), (26, expected_legacy))
        self.assertEqual(self.values(modern), (26, expected_modern))
        self.assertNotEqual(expected_modern, self.published[-1][1][-120:])

    def test_camera_stop_gates_hosted_output_without_stopping_continuous_tracking(self):
        camera, predictor = self.prediction()
        self.feed(1)
        before = self.values(predictor)
        self.assertEqual(self.client.command(Command.STOP, camera), 0)
        count = self.runtime.frames_published
        for sequence in range(2, 6):
            self.feed(sequence)
        self.assertEqual(self.runtime.frames_published, count + 4)
        self.assertEqual(self.runtime.state, EyeRuntimeState.RUNNING)
        self.assertFalse(self.runtime.session.closed)
        self.assertEqual(self.client.output(camera, [1]), (-1, b''))
        self.assertEqual(self.values(predictor), before)
        self.assertEqual(self.client.command(Command.START, camera), 0)
        self.feed(6)
        self.assertEqual(self.values(predictor)[0], 6)

    def test_stopped_prediction_freezes_history_and_bounds_retained_inputs(self):
        _, predictor = self.prediction()
        reference = Reference(14)
        for sequence in range(1, 26):
            self.feed(sequence)
            reference.step(self.raw_by_sequence[sequence])
        self.assertEqual(self.client.command(Command.STOP, predictor), 0)
        for sequence in range(26, 46):
            self.feed(sequence)
        self.assertEqual(self.client.output(predictor, [0]), (-1, b''))
        self.assertEqual(self.client.command(Command.START, predictor), 0)
        # The original generic worker retains two pending inputs while stopped.
        expected = reference.step(self.raw_by_sequence[44])
        self.assertEqual(self.values(predictor), (44, expected))
        self.feed(46)
        expected = reference.step(self.raw_by_sequence[45])
        self.assertEqual(self.values(predictor), (45, expected))

    def test_release_initialize_and_destroy_apply_distinct_lifetimes(self):
        camera, predictor = self.prediction()
        for sequence in range(1, 31):
            self.feed(sequence)
        self.assertEqual(self.client.command(Command.STOP, predictor), 0)
        self.assertEqual(self.client.command(Command.RELEASE, predictor), 0)
        self.assertEqual(self.client.command(Command.INITIALIZE, predictor), 0)
        self.assertEqual(self.client.command(Command.INITIALIZE, predictor), 0)
        self.assertEqual(self.client.command(Command.START, predictor), 0)
        self.assertEqual(self.client.output(predictor, [0]), (13, b''))
        self.feed(31)
        self.assertEqual(self.values(predictor), (31, Reference(14).step(self.raw_by_sequence[31])))
        self.assertEqual(self.client.command(Command.DESTROY, predictor), 0)
        replacement = self.create(14)
        self.assertNotEqual(replacement, predictor)
        self.assertEqual(self.client.output(predictor, [0]), (1011, b''))
        self.assertEqual(self.client.output(replacement, [0]), (13, b''))
        self.assertEqual(self.client.request(16, camera, replacement, 1)[0], 0)
        self.feed(32)
        self.assertEqual(self.values(replacement), (32, Reference(14).step(self.raw_by_sequence[32])))

    def test_hosted_sensitivity_and_bypass_do_not_change_continuous_runtime(self):
        camera, predictor = self.prediction()
        self.assertEqual(self.client.request(20, camera, 2, 3, payload=struct.pack('<d', .007))[0], 0)
        self.assertFalse(self.runtime.gaze_smoother.enabled)
        self.assertEqual(self.client.request(20, predictor, 0, 0, payload=b'\x01')[0], 0)
        self.assertFalse(self.runtime.prediction_history.v2_bypass)
        self.feed(1, x=1.)
        self.feed(2, x=10.)
        status, data = self.client.output(camera, [3])
        self.assertEqual(status, 0)
        hosted = Verbose.from_buffer_copy(data)
        continuous = Verbose.from_buffer_copy(self.published[-1][1][:200])
        self.assertTrue(1. < hosted.left.origin_mm.x < 10.)
        self.assertEqual(continuous.left.origin_mm.x, 10.)
        sequence, values = self.values(predictor)
        self.assertEqual(sequence, 2)
        self.assertEqual(struct.unpack_from('<3f', values), (0., .75, .25))
        self.assertNotEqual(values, self.published[-1][1][-120:])

    def test_destroy_retires_existing_subscribers_before_recreating_same_kind(self):
        camera, predictor = self.prediction()
        peer = self.callback(predictor)
        self.feed(1)
        self.receive_frame(peer)
        self.assertEqual(self.client.command(Command.DESTROY,predictor),0)
        replacement = self.create(14)
        self.assertEqual(self.client.request(16,camera,replacement,1)[0],0)
        self.feed(2)
        self.assertEqual(peer.recv(1),b'')
        new_peer = self.callback(replacement)
        payload = self.receive_frame(new_peer)
        self.assertEqual(struct.unpack_from('<i',payload,20120)[0],2)

    def test_replacement_retains_hosted_history_and_rejects_split_old_generation(self):
        camera, predictor = self.prediction()
        reference = Reference(14)
        for sequence in range(1, 31):
            self.feed(sequence)
            reference.step(self.raw_by_sequence[sequence])
        self.assertEqual(self.client.output(camera, [3], sequence=200)[0], 0)
        engine = self.runtime.hosted_eye
        self.service.state.value = 'closed'
        self.runtime.close()
        replacement = self.make_service()
        self.host.replace_service(replacement)
        self.assertIs(replacement.runtime.hosted_eye, engine)
        self.feed(31, runtime=replacement.runtime)
        expected = reference.step(self.raw_by_sequence[31])
        self.assertEqual(self.client.output(predictor, [2, 3, 0], sequence=201), (13, b''))
        self.assertEqual(self.values(predictor), (31, expected))
        self.assertFalse(replacement.runtime.session.closed)
        self.assertEqual(self.host.context_count, 1)

    def test_registered_preview_uses_the_camera_input_of_a_queued_prediction(self):
        self.assertEqual(self.client.request(1, 0, 0, 0x4c46, payload=b'0.1.0-linux;SRSNAP1'),
                         (0, b'SRSNAP01'))
        camera, predictor = self.prediction()
        def read(target):
            return self.client.request(0x4c53, camera, target, 2)

        self.assertEqual(read(predictor), (13, b''))
        self.assertEqual(self.client.command(Command.STOP, predictor), 0)
        for seq in range(1, 4):
            self.feed(seq)
        self.assertEqual(read(predictor), (-1, b''))
        self.assertEqual(self.client.command(Command.START, predictor), 0)
        # Two inputs are retained while stopped. On Start only #2 is consumed.
        status, body = read(predictor)
        self.assertEqual(status, 0)
        predicted = EyeDataV2.from_buffer_copy(body)
        self.assertEqual((predicted.frame_sequence, predicted.timestamp), (2, 16))
        camera_fields = self.runtime.hosted_eye.read(14).camera_input.fields
        self.assertEqual(bytes(predicted.verbose.left.origin_mm),
                         bytes(Verbose.from_buffer_copy(camera_fields[3]).left.origin_mm))
        base = len(bytes(predicted))
        self.assertEqual(body[base:base+len(camera_fields[3])], camera_fields[3])
        self.assertEqual(body[-20120:-120], camera_fields[0])
        self.assertEqual(body[-120:], self.runtime.hosted_eye.read(14).fields[0])
        self.assertEqual(EyeDataV2.from_buffer_copy(read(0xffff)[1]).frame_sequence, 3)
        sensor_time = self.runtime.hosted_eye.read(14).camera_input.published_monotonic_ns
        with patch('sranipal_linux.eye_snapshot.time', SimpleNamespace(monotonic_ns=lambda: sensor_time+500000001)):
            self.assertEqual(read(predictor), (13, b''))
        # The next producer inherits the numerical history, but the queued
        # input #3 and both published records belong to the previous capture.
        self.service.state.value = 'closed'
        self.runtime.close()
        replacement = self.make_service()
        self.host.replace_service(replacement)
        self.assertEqual(read(predictor), (13, b''))
        self.assertEqual(read(0xffff), (13, b''))
        self.feed(4, runtime=replacement.runtime)
        self.assertEqual(EyeDataV2.from_buffer_copy(read(predictor)[1]).frame_sequence, 4)


if __name__ == '__main__':
    unittest.main()
