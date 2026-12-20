"""Native callbacks consume controlled ViveSR PUB packets, without frame files."""
from contextlib import ExitStack
import ctypes as C
import os
from queue import Empty, Queue
import select
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch

from sranipal_linux.frames import EyeData, EyeDataV2, Verbose
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_server import ContextRequests


class ControlledPublications:
    """An original-format PUB peer; test code supplies every publication."""
    def __init__(self):
        self.messages = {kind: Queue() for kind in (11, 12, 14)}
        self.connections = {kind: 0 for kind in self.messages}
        self.disconnections = {kind: 0 for kind in self.messages}
        self.changed = threading.Condition()
        self.stopping = threading.Event()

    def install(self, resources):
        # These tests control the wire bytes seen by the compiled SDK. Hook
        # whichever publisher the host selects, including malformed packets.
        for entry in ('sranipal_linux.runtime_host._serve_subscriber',
                      'sranipal_linux.rust_file_callback.RustFileCallbacks.serve_peer'):
            resources.enter_context(patch(entry, side_effect=self.serve))

    def serve(self, peer, kind, *_args, **_kwargs):
        connected = False
        try:
            peer.settimeout(1)
            handshake = b''
            while len(handshake) < 8:
                part = peer.recv(8-len(handshake))
                if not part:
                    return
                handshake += part
            if handshake != bytes.fromhex('0053500000210000'):
                return
            peer.sendall(bytes.fromhex('0053500000200000'))
            with self.changed:
                self.connections[kind] += 1
                connected = True
                self.changed.notify_all()
            while not self.stopping.is_set():
                if select.select([peer], [], [], 0)[0] and not peer.recv(1, socket.MSG_PEEK):
                    return
                try:
                    message = self.messages[kind].get(timeout=.01)
                except Empty:
                    continue
                peer.sendall(message)
        except (OSError, ValueError):
            return
        finally:
            if connected:
                with self.changed:
                    self.disconnections[kind] += 1
                    self.changed.notify_all()

    def wait(self, kind, count=1):
        with self.changed:
            return self.changed.wait_for(lambda: self.connections[kind] >= count, 2)

    def wait_closed(self, kind, count):
        with self.changed:
            return self.changed.wait_for(lambda: self.disconnections[kind] >= count, 2)

    def publish(self, kind, payload):
        self.messages[kind].put(struct.pack('>Q', len(payload))+payload)


def camera(sequence, timestamp, x):
    verbose = Verbose()
    verbose.left.validity = 3
    verbose.left.origin_mm.x = x
    verbose.left.openness = .875
    return bytes(20000)+struct.pack('<ii', sequence, timestamp)+bytes(verbose)


def prediction(kind, openness):
    values = [.9, .8, openness, .75]+[.1]*(2 if kind == 12 else 26)
    return struct.pack('<'+'f'*len(values), *values)+bytes(20000)+struct.pack('<ii', 1, 2)


class NativeCallbackSubscriptionTests(unittest.TestCase):
    def setUp(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('Native SDK test library not selected')
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        directory = self.resources.enter_context(tempfile.TemporaryDirectory())
        self.resources.enter_context(patch.dict(os.environ,
            SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_HID_NODE='frame',
            SRANIPAL_LINUX_EYE_ENABLED='1'))
        self.lib = C.CDLL(library)
        self.lib.Initial.argtypes = [C.c_int32, C.c_void_p]
        self.lib.Release.argtypes = [C.c_int32]
        self.lib.RegisterEyeDataCallback_v2.argtypes = [C.c_void_p]
        self.lib.UnregisterEyeDataCallback_v2.argtypes = [C.c_void_p]
        self.lib.RegisterEyeDataCallback.argtypes = [C.c_void_p]
        self.lib.UnregisterEyeDataCallback.argtypes = [C.c_void_p]
        self.lib.Release(0)
        self.lib.Release(2)
        self.lib.SRanipalLinux_DestroyRuntimeConnection()
        self.publications = ControlledPublications()
        self.publications.install(self.resources)
        self.commands = []
        original = ContextRequests.handle
        def record(context, request):
            self.commands.append(struct.unpack_from('<H', request, 6)[0])
            return original(context, request)
        self.resources.enter_context(patch.object(ContextRequests, 'handle', record))
        self.host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')))
        port, _ = self.host.start(0, 0)
        self.resources.callback(self.host.close)
        self.resources.callback(self.publications.stopping.set)
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port)))
        self.resources.callback(self.lib.SRanipalLinux_DestroyRuntimeConnection)
        self.resources.callback(self.lib.Release, 2)
        self.samples = Queue()
        @C.CFUNCTYPE(None, C.POINTER(EyeDataV2))
        def callback(pointer):
            self.samples.put(bytes(pointer.contents))
        self.callback = callback  # Keep the C callback alive until unregistered.
        self.resources.callback(self.lib.UnregisterEyeDataCallback_v2, callback)
        self.assertEqual(self.lib.Initial(2, None), 0)
        self.assertEqual(self.lib.RegisterEyeDataCallback_v2(callback), 0)
        self.assertTrue(self.publications.wait(11))
        self.assertTrue(self.publications.wait(14))

    def sample(self):
        return EyeDataV2.from_buffer_copy(self.samples.get(timeout=2))

    def prime_prediction(self, openness):
        self.publications.publish(14, prediction(14, openness))
        # Streams are independent. Camera-before-predictor ordering is valid;
        # wait for the cache update rather than asserting cross-stream order.
        deadline = time.monotonic()+2
        while time.monotonic() < deadline:
            self.publications.publish(11, camera(7, 8, 1.))
            if self.sample().verbose.left.openness == openness:
                return
        self.fail('Prediction cache was not updated')

    def test_camera_publications_drive_delivery_with_retained_predictor_cache(self):
        self.prime_prediction(.25)
        self.commands.clear()
        packet = camera(17, 42, 2.)
        self.publications.publish(11, packet)
        first = self.sample()
        self.assertEqual((first.frame_sequence, first.timestamp, first.verbose.left.origin_mm.x,
                          first.verbose.left.openness), (17, 42, 2., .25))
        self.publications.publish(11, packet)
        self.assertEqual(bytes(self.sample()), bytes(first))
        self.assertNotIn(17, self.commands)  # No GetMultiData polling or frame-file wakeup.
        self.publications.publish(14, prediction(14, .5))
        with self.assertRaises(Empty):
            self.samples.get(timeout=.04)
        self.publications.publish(11, camera(18, 43, 3.))
        updated = self.sample()
        self.assertEqual((updated.frame_sequence, updated.verbose.left.openness), (18, .5))

    def test_invalid_payload_length_retires_stream_without_callback(self):
        self.publications.messages[11].put(struct.pack('>Q', 20209))
        with self.assertRaises(Empty):
            self.samples.get(timeout=.04)
        self.assertTrue(self.publications.wait(11, 2))
        self.publications.publish(11, camera(19, 44, 4.))
        self.assertEqual(self.sample().frame_sequence, 19)

    def test_camera_only_subscriptions_use_camera_fields_for_both_sdk_versions(self):
        self.assertEqual(self.lib.Release(2), 0)
        self.assertTrue(self.publications.wait_closed(11, 1))
        @C.CFUNCTYPE(None, C.POINTER(EyeData))
        def legacy(pointer):
            self.samples.put(bytes(pointer.contents))
        self.resources.callback(self.lib.Release, 0)
        self.resources.callback(self.lib.UnregisterEyeDataCallback, legacy)
        # This explicit invalid node cannot enumerate or access headset devices.
        with patch.dict(os.environ, SRANIPAL_LINUX_HID_NODE='invalid-node'):
            for connection, (version, callback, frame_type) in enumerate(
                    ((0, legacy, EyeData), (2, self.callback, EyeDataV2)), start=2):
                with self.subTest(version=version):
                    self.assertEqual(self.lib.Initial(version, None), 0)
                    register = self.lib.RegisterEyeDataCallback if version == 0 else self.lib.RegisterEyeDataCallback_v2
                    self.assertEqual(register(callback), 0)
                    # Register completes the INFO lookup. Wait for this PUB
                    # connection before supplying that subscriber's first packet.
                    self.assertTrue(self.publications.wait(11, connection))
                    for valid, no_user in ((3, 1), (2, 0)):
                        payload = bytearray(camera(31+valid, 72, 4.))
                        struct.pack_into('<Q', payload, 20008, valid)
                        self.publications.publish(11, bytes(payload))
                        actual = frame_type.from_buffer_copy(self.samples.get(timeout=2))
                        self.assertEqual((actual.frame_sequence, actual.timestamp, actual.no_user,
                                          actual.verbose.left.origin_mm.x, actual.verbose.left.openness),
                                         (31+valid, 72, no_user, 4., .875))
                    self.assertEqual(self.lib.Release(version), 0)
                    self.assertTrue(self.publications.wait_closed(11, connection))

    def test_partial_frame_does_not_block_release_or_dispatch(self):
        self.publications.messages[11].put(struct.pack('>Q', 20208)+bytes(16))
        with self.assertRaises(Empty):
            self.samples.get(timeout=.03)
        started = time.monotonic()
        self.assertEqual(self.lib.Release(2), 0)
        self.assertLess(time.monotonic()-started, .5)
        with self.assertRaises(Empty):
            self.samples.get(timeout=.03)


if __name__ == '__main__':
    unittest.main()
