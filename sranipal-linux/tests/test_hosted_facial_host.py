"""Loopback hosted facial ownership, including the real local raw-input link."""
from contextlib import ExitStack
import ctypes as C
import os
import select
import socket
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from sranipal_linux.facial_input import FacialInputServer
from sranipal_linux.frames import EyeDataV2, LipDataV1, LipDataV2, LipWire, LipWireV1, publish
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
from sranipal_linux.live_readout import DEFAULT_MAX_AGE_NS
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand as Command
from test_hosted_facial import raw_sample
from test_runtime_global_modules import WireClient


def image_sample(index):
    return bytes([index & 255]) * 320000


class Producer:
    """Synthetic continuous producer; no capture, model, or physical controls."""
    def __init__(self):
        self.state = SimpleNamespace(value='running')
        self.hosted_facial = None
        self.frames_published = 0
        self.processors = {10: LipPostprocessorV1(), 15: LipPostprocessor()}

    def attach_hosted_facial(self, engine):
        self.hosted_facial = engine

    def feed(self, index):
        raw, image = raw_sample(index), image_sample(index)
        for kind, cls in ((10, LipWireV1), (15, LipWire)):
            frame = cls()
            frame.frame, frame.time = index, index * 16
            frame.weights[:] = self.processors[kind].step(raw)
            publish(frame, preview=image)
        self.frames_published += 1
        if self.hosted_facial is not None:
            self.hosted_facial.feed(image, raw, timestamp_ms=index * 16,
                                    published_ns=time.monotonic_ns())


class HostFixture(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.directory = self.resources.enter_context(tempfile.TemporaryDirectory())
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith('SRANIPAL_LINUX_')}
        environment.update(SRANIPAL_LINUX_FRAME_DIR=self.directory,
                           SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_EYE_ENABLED='1')
        self.resources.enter_context(patch.dict(os.environ, environment, clear=True))

    def start_host(self, host):
        self.host = host
        self.master, _ = host.start(0, 0)
        self.resources.callback(host.close)
        self.client = WireClient(self.master, 815)
        self.resources.callback(self.client.close)
        self.assertEqual(self.client.register(), 0)

    def create(self, kind, *, start=True):
        status, handle = self.client.create(kind)
        self.assertEqual(status, 0)
        self.assertEqual(self.client.command(Command.INITIALIZE, handle), 0)
        if start:
            self.assertEqual(self.client.command(Command.START, handle), 0)
        return handle

    def pair(self):
        camera = self.create(9)
        predictors = {kind: self.create(kind) for kind in (10, 15)}
        for predictor in predictors.values():
            self.assertEqual(self.client.request(16, camera, predictor, 1)[0], 0)
        return camera, predictors

    def values(self, handle):
        status, data = self.client.output(handle, [2, 3, 0])
        self.assertEqual(status, 0)
        return (*struct.unpack_from('<ii', data), data[8:])

    def expect(self, handle, sequence, index, reference):
        expected = np.asarray(reference.step(raw_sample(index)), dtype='<f4').tobytes()
        self.assertEqual(self.values(handle), (sequence, index * 16, expected))
        return expected

    def poison(self):
        for cls in (LipWireV1, LipWire):
            frame = cls()
            frame.frame, frame.time = 999, 999
            frame.weights[:] = [123.] * len(frame.weights)
            publish(frame, preview=image_sample(255))

    def wait_for(self, condition, message, *, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.002)
        self.fail(message)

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
            chunk = peer.recv(size - len(result))
            self.assertTrue(chunk, 'Callback peer closed before the complete payload')
            result.extend(chunk)
        return bytes(result)

    def receive_frame(self, peer):
        size, = struct.unpack('>Q', self.receive_exact(peer, 8))
        self.assertLessEqual(size, 320248)
        return self.receive_exact(peer, size)


class HostedFacialHostTests(HostFixture):
    def setUp(self):
        super().setUp()
        self.producer = Producer()
        self.start_host(RuntimeHost(self.producer, ready_state='running', module_types=(9, 10, 15)))

    def test_polling_and_callbacks_ignore_continuous_files(self):
        for index in range(1, 31):
            self.producer.feed(index)
        camera, predictors = self.pair()
        peers = {kind: self.callback(handle) for kind, handle in predictors.items()}
        self.assertEqual(self.client.output(camera, [1]), (13, b''))
        for handle in predictors.values():
            self.assertEqual(self.client.output(handle, [0]), (13, b''))
        self.assertFalse(select.select(list(peers.values()), [], [], .03)[0])
        self.producer.feed(31)
        for kind, reference in ((10, LipPostprocessorV1()), (15, LipPostprocessor())):
            expected = self.expect(predictors[kind], 1, 31, reference)
            self.assertNotEqual(expected, self.producer.processors[kind].step(raw_sample(31))[:len(expected)//4].tobytes())
            self.assertEqual(self.receive_frame(peers[kind]),
                             expected + image_sample(31) + struct.pack('<ii', 1, 496))
        self.poison()
        self.assertEqual(self.client.output(camera, [0, 1, 2]),
                         (0, image_sample(31) + struct.pack('<ii', 1, 496)))
        for kind, handle in predictors.items():
            self.assertEqual(self.values(handle)[:2], (1, 496))
            self.assertFalse(select.select([peers[kind]], [], [], .03)[0])

    def test_each_facial_predictor_delivers_burst_frames_in_publication_order(self):
        _, predictors = self.pair()
        peers = {kind: self.callback(handle) for kind, handle in predictors.items()}
        for index in range(1, 7):
            self.producer.feed(index)
        for peer in peers.values():
            observed = [struct.unpack_from('<ii', self.receive_frame(peer), -8) for _ in range(6)]
            self.assertEqual(observed, [(index, index * 16) for index in range(1, 7)])

    def test_release_initialize_preserve_lip_histories_and_queued_inputs(self):
        camera, predictors = self.pair()
        references = {10: LipPostprocessorV1(), 15: LipPostprocessor()}
        for index in range(1, 181):
            self.producer.feed(index)
            for reference in references.values():
                reference.step(raw_sample(index))
        engine = self.producer.hosted_facial
        processors = {kind: engine._modules[kind].processor for kind in predictors}
        for handle in predictors.values():
            self.assertEqual(self.client.command(Command.STOP, handle), 0)
        for index in range(181, 186):
            self.producer.feed(index)
        for kind, handle in predictors.items():
            self.assertEqual(self.client.output(handle, [0]), (-1, b''))
            self.assertEqual(bytes(processors[kind].memory), bytes(references[kind].memory))
            for command in (Command.RELEASE, Command.INITIALIZE, Command.START):
                self.assertEqual(self.client.command(command, handle), 0)
            self.assertIs(engine._modules[kind].processor, processors[kind])
            self.expect(handle, 184, 184, references[kind])
        self.producer.feed(186)
        for kind, handle in predictors.items():
            self.expect(handle, 185, 185, references[kind])
        self.assertEqual(self.client.output(camera, [1]), (0, struct.pack('<i', 186)))

    def test_camera_stop_release_initialize_retains_counter_without_stopping_producer(self):
        camera, predictors = self.pair()
        self.producer.feed(10)
        saved = {kind: self.values(handle) for kind, handle in predictors.items()}
        self.assertEqual(self.client.command(Command.STOP, camera), 0)
        count = self.producer.frames_published
        for index in range(11, 16):
            self.producer.feed(index)
        self.assertEqual(self.producer.frames_published, count + 5)
        self.assertEqual(self.producer.state.value, 'running')
        self.assertEqual(self.client.output(camera, [1]), (-1, b''))
        for kind, handle in predictors.items():
            self.assertEqual(self.values(handle), saved[kind])
        for command in (Command.RELEASE, Command.INITIALIZE, Command.START):
            self.assertEqual(self.client.command(command, camera), 0)
        self.assertEqual(self.client.output(camera, [1]), (13, b''))
        self.producer.feed(16)
        self.assertEqual(self.client.output(camera, [1, 2]), (0, struct.pack('<ii', 2, 256)))
        for handle in predictors.values():
            self.assertEqual(self.values(handle)[:2], (2, 256))

    def test_replacement_attaches_same_engine_and_retains_counter_and_histories(self):
        camera, predictors = self.pair()
        references = {10: LipPostprocessorV1(), 15: LipPostprocessor()}
        for index in range(1, 41):
            self.producer.feed(index)
            for reference in references.values():
                reference.step(raw_sample(index))
        peer = self.callback(predictors[15])
        self.receive_frame(peer)
        engine = self.producer.hosted_facial
        self.producer.state.value = 'closed'
        replacement = Producer()
        self.host.replace_service(replacement)
        self.assertIs(replacement.hosted_facial, engine)
        replacement.feed(41)
        for kind, handle in predictors.items():
            self.expect(handle, 41, 41, references[kind])
        self.assertEqual(self.client.output(camera, [1]), (0, struct.pack('<i', 41)))
        callback = self.receive_frame(peer)
        self.assertEqual(callback, b''.join(engine.read(15).fields))
        self.assertEqual(self.host.context_count, 1)

    def test_destroy_retires_callbacks_and_recreated_predictor_has_fresh_history(self):
        camera, predictors = self.pair()
        for index in range(1, 41):
            self.producer.feed(index)
        peer = self.callback(predictors[15])
        self.receive_frame(peer)
        self.assertEqual(self.client.command(Command.DESTROY, predictors[15]), 0)
        replacement = self.create(15)
        self.assertNotEqual(replacement, predictors[15])
        self.assertEqual(self.client.output(predictors[15], [0]), (1011, b''))
        self.assertEqual(self.client.output(replacement, [0]), (13, b''))
        self.assertEqual(self.client.request(16, camera, replacement, 1)[0], 0)
        self.producer.feed(41)
        self.expect(replacement, 41, 41, LipPostprocessor())
        self.assertEqual(peer.recv(1), b'')

    @unittest.skipUnless(os.getenv('SRANIPAL_TEST_LIBRARY'), 'Native SDK test library not selected')
    def test_native_lip_getters_read_dedicated_versions_and_obey_stopped_prediction(self):
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(self.master)))
        lib = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        lib.SRanipalLinux_DestroyRuntimeConnection()
        self.resources.callback(lib.SRanipalLinux_DestroyRuntimeConnection)
        lib.Initial.argtypes = [C.c_int32, C.c_void_p]
        lib.Initial.restype = C.c_int32
        self.assertEqual(lib.Initial(1, None), 0)
        self.assertEqual(lib.Initial(3, None), 0)
        self.resources.callback(lib.Release, 1)
        self.resources.callback(lib.Release, 3)
        references = {10: LipPostprocessorV1(), 15: LipPostprocessor()}
        expected = {}
        for index in range(1, 41):
            self.producer.feed(index)
            for kind, reference in references.items():
                expected[kind] = reference.step(raw_sample(index)).astype('<f4').tobytes()
        self.poison()
        owner_zero = WireClient(self.master, 0)
        self.resources.callback(owner_zero.close)
        for kind, cls, getter in ((10, LipDataV1, lib.GetLipData), (15, LipDataV2, lib.GetLipData_v2)):
            with self.subTest(kind=kind):
                getter.argtypes, getter.restype = [C.POINTER(cls)], C.c_int32
                image = (C.c_ubyte * 320001).from_buffer_copy(bytes([0xa5]) * 320001)
                frame = cls()
                frame.image = C.addressof(image)
                self.assertEqual(getter(C.byref(frame)), 0)
                self.assertEqual((frame.frame, frame.time, bytes(frame.weights)), (40, 640, expected[kind]))
                self.assertEqual(bytes(image), image_sample(40) + b'\xa5')
                frame.image = None
                self.assertEqual(getter(C.byref(frame)), 0)
                previous = bytes(frame)
                handle = self.host._module_registry.modules[kind]
                self.assertEqual(owner_zero.command(Command.STOP, handle), 0)
                self.assertEqual(getter(C.byref(frame)), -1)
                self.assertEqual(bytes(frame), previous)


class ExternalHostedFacialHostTests(HostFixture):
    def setUp(self):
        super().setUp()
        self.server = self.start_server('synthetic-facial-camera-A')
        eye = SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=SimpleNamespace())
        self.start_host(RuntimeHost(eye, external_face=True, external_face_input=True))
        self.wait_connection(self.server)
        self.send(0)

    def start_server(self, source):
        server = FacialInputServer(source, directory=self.directory).start()
        self.resources.callback(server.close)
        return server

    def wait_connection(self, server):
        self.wait_for(lambda: server.snapshot()['clients'] == 1 and
                      self.host.facial_input_status()['connected'], 'Raw facial connection did not become ready')

    def send(self, index, *, server=None):
        server = self.server if server is None else server
        stamp = time.monotonic_ns()
        self.assertTrue(server.publish(image_sample(index), raw_sample(index), timestamp_ms=index * 16,
                                       published_ns=stamp, generation=server.generation))
        self.wait_for(lambda: self.host._facial_last_input_ns == stamp,
                      'Host did not accept the synthetic raw facial input')

    def test_raw_transport_drives_lifecycle_without_disturbing_eye_output(self):
        camera, predictors = self.pair()
        eye_camera = self.create(11)
        eye = EyeDataV2()
        eye.frame_sequence = 77
        publish(eye)
        references = {10: LipPostprocessorV1(), 15: LipPostprocessor()}
        for index in range(1, 31):
            self.send(index)
            for reference in references.values():
                reference.step(raw_sample(index))
        self.assertEqual(self.client.command(Command.STOP, predictors[15]), 0)
        for index in range(31, 36):
            self.send(index)
            references[10].step(raw_sample(index))
        self.assertEqual(self.client.output(predictors[15], [0]), (-1, b''))
        self.assertEqual(self.client.command(Command.START, predictors[15]), 0)
        self.expect(predictors[15], 34, 34, references[15])
        self.assertEqual(self.client.command(Command.STOP, camera), 0)
        self.send(36)
        self.assertEqual(self.client.output(camera, [1]), (-1, b''))
        self.assertEqual(self.client.command(Command.START, camera), 0)
        self.send(37)
        self.assertEqual(self.client.output(camera, [1]), (0, struct.pack('<i', 36)))
        self.expect(predictors[15], 35, 35, references[15])
        publish(eye)
        self.assertEqual(self.client.output(eye_camera, [1]), (0, struct.pack('<i', 77)))
        self.poison()
        self.assertEqual(self.values(predictors[15])[:2], (35, 560))
        self.assertTrue(self.server.publish(image_sample(38), raw_sample(38), timestamp_ms=608,
            published_ns=time.monotonic_ns() - DEFAULT_MAX_AGE_NS - 1, generation=self.server.generation))
        self.wait_for(lambda: self.host.facial_input_status()['stale_inputs'] > 0 and
                      self.host._facial_last_input_ns is None, 'Stale raw input was not rejected')
        self.assertEqual(self.client.output(predictors[15], [0]), (13, b''))
        self.assertEqual(self.client.create(15)[0], 1023)
        publish(eye)
        self.assertEqual(self.client.output(eye_camera, [1]), (0, struct.pack('<i', 77)))

    def test_reopened_camera_cannot_publish_pre_disconnect_prediction_or_queued_images(self):
        camera, predictors = self.pair()
        self.send(1)
        self.assertEqual(self.client.command(Command.STOP, predictors[10]), 0)
        self.send(2)
        self.send(3)
        self.server.close()
        self.wait_for(lambda: self.host._facial_last_input_ns is None, 'Raw source did not disconnect')
        replacement = self.start_server('synthetic-facial-camera-A')
        self.wait_connection(replacement)
        predictor = self.host._hosted_facial._modules[15].processor
        with patch.object(predictor, 'step', side_effect=ValueError('first new prediction failed')):
            self.send(4, server=replacement)
        self.assertEqual(self.client.output(camera, [2]), (0, struct.pack('<i', 64)))
        self.assertEqual(self.client.output(predictors[15], [3]), (13, b''))
        self.assertEqual(self.client.command(Command.START, predictors[10]), 0)
        self.assertEqual(self.client.output(predictors[10], [3]), (0, struct.pack('<i', 64)))
        self.send(5, server=replacement)
        self.assertEqual(self.client.output(predictors[15], [3]), (0, struct.pack('<i', 64)))

    def test_disconnect_and_other_source_never_fall_back_to_final_files(self):
        camera, predictors = self.pair()
        reference = LipPostprocessor()
        self.send(1)
        self.expect(predictors[15], 1, 1, reference)
        engine = self.host._hosted_facial
        snapshot = engine.read(15)
        self.server.close()
        self.wait_for(lambda: self.host._facial_last_input_ns is None,
                      'Disconnected producer remained available')
        self.poison()
        self.assertEqual(self.client.output(camera, [1]), (13, b''))
        self.assertEqual(self.client.output(predictors[15], [0]), (13, b''))
        rejected = self.start_server('synthetic-facial-camera-B')
        self.wait_connection(rejected)
        self.assertTrue(rejected.publish(image_sample(2), raw_sample(2), timestamp_ms=32,
            published_ns=time.monotonic_ns(), generation=rejected.generation))
        self.wait_for(lambda: self.host.facial_input_status()['callback_errors'] > 0,
                      'Changed physical source identity was not rejected')
        self.assertIn('camera identity changed', self.host.facial_input_status()['last_error'])
        self.assertIs(engine.read(15), snapshot)
        self.assertEqual(self.client.output(predictors[15], [0]), (13, b''))
        rejected.close()
        replacement = self.start_server('synthetic-facial-camera-A')
        self.wait_connection(replacement)
        self.send(3, server=replacement)
        self.assertIs(self.host._hosted_facial, engine)
        self.expect(predictors[15], 2, 3, reference)
        self.assertEqual(self.client.output(camera, [1]), (0, struct.pack('<i', 2)))


if __name__ == '__main__':
    unittest.main()
