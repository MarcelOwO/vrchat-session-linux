"""Offline SRanipal callback wire comparisons and host lifecycle regressions."""
from contextlib import ExitStack
import os
import select
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.hosted_eye import HostedEyeSnapshot
from sranipal_linux.hosted_facial import HostedFacialSnapshot
from sranipal_linux.hosted_publications import HostedPublications, NativeModulePublications
from sranipal_linux.runtime_host import RuntimeHost, _serve_subscriber
from sranipal_linux.runtime_protocol import ModuleCommand as Command
from sranipal_linux.rust_library import default_library
from test_hosted_eye import sample
from test_hosted_facial import raw_sample
from test_runtime_global_modules import WireClient


SUB = bytes.fromhex('0053500000210000')
ACK = bytes.fromhex('0053500000200000')
KINDS = (9, 10, 11, 12, 14, 15)
WEIGHTS = {10: 27, 12: 6, 14: 30, 15: 60}


def snapshot(kind, sequence, marker, *, wearable=False):
    eye = kind in (11, 12, 14)
    image = bytes([marker]) * (20000 if eye else 320000)
    metadata = struct.pack('<i', sequence), struct.pack('<i', sequence * 8)
    if kind == 11:
        fields = (b'' if wearable else image, *metadata, bytes([marker + 1]) * 200)
    elif kind == 9:
        fields = (image, *metadata)
    else:
        fields = (struct.pack('<f', marker / 16) * WEIGHTS[kind], image, *metadata)
    frame_type = HostedEyeSnapshot if eye else HostedFacialSnapshot
    return frame_type(kind, fields, marker, time.monotonic_ns())


def read_exact(peer, size, *, max_chunk=65536):
    data = bytearray()
    while len(data) < size:
        chunk = peer.recv(min(max_chunk, size - len(data)))
        if not chunk:
            raise EOFError(f'Callback closed after {len(data)} of {size} bytes')
        data.extend(chunk)
    return bytes(data)


def read_payload(peer, *, max_chunk=65536):
    size, = struct.unpack('>Q', read_exact(peer, 8))
    if size > 320248:
        raise AssertionError(f'Unexpected callback wire length {size}')
    return read_exact(peer, size, max_chunk=max_chunk)


def subscribe(peer):
    for chunk in (SUB[:1], SUB[1:4], SUB[4:]):
        peer.sendall(chunk)
    ack = read_exact(peer, 8, max_chunk=2)
    if ack != ACK:
        raise AssertionError(f'Unexpected SP handshake reply {ack.hex()}')


@unittest.skipUnless(default_library().is_file(), 'Build the release Rust library first')
class RustCallbackHubTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def hub(self, kind):
        from sranipal_linux.rust_callback_hub import RustCallbackHub
        hub = RustCallbackHub(kind)
        self.stack.callback(hub.close)
        return hub

    def peer(self, serve, *, send_buffer=None, handshake=True, expect_rejection=False):
        server, client = socket.socketpair()
        client.settimeout(3)
        if send_buffer:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, send_buffer)
        errors = []
        stopping = threading.Event()

        def session():
            with server:
                try:
                    serve(server)
                except OSError as error:
                    if not stopping.is_set() and not expect_rejection:
                        errors.append(error)
                except Exception as error:
                    errors.append(error)

        thread = threading.Thread(target=session, daemon=True)
        thread.start()

        def finish():
            stopping.set()
            client.close()
            thread.join(3)
            self.assertFalse(thread.is_alive(), 'Callback worker did not stop')
            self.assertFalse(errors, errors)

        self.stack.callback(finish)
        if handshake:
            subscribe(client)
        return client

    def test_six_wire_layouts_order_duplicates_late_join_and_wearable_padding(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                hub = self.hub(kind)
                python = HostedPublications()
                py = self.peer(lambda peer: _serve_subscriber(
                    peer, kind, lambda _: True, (), publications=python))
                native = self.peer(hub.serve_peer)
                frames = [snapshot(kind, 6, 1), snapshot(kind, 6, 2), snapshot(kind, 7, 3)]
                frames.insert(2, frames[1])  # An identical publication also produces a packet.
                if kind == 11:
                    frames.append(snapshot(kind, 8, 4, wearable=True))
                for frame in frames:
                    python.publish(frame)
                    hub.publish(frame)
                for frame in frames:
                    fields = frame.fields
                    if not fields[0]:
                        fields = (bytes(20000), *fields[1:])
                    expected = b''.join(fields)
                    self.assertEqual(read_payload(py), expected)
                    self.assertEqual(read_payload(native, max_chunk=997), expected)
                late = self.peer(hub.serve_peer)
                self.assertEqual(read_payload(late), expected)
                self.assertFalse(select.select([late], [], [], .02)[0])

    def test_malformed_and_truncated_handshakes_are_isolated(self):
        hub = self.hub(11)
        frame = snapshot(11, 17, 1)
        hub.publish(frame)
        for handshake in (b'', SUB[:5], ACK, SUB[:-1] + b'\x01'):
            with self.subTest(handshake=handshake):
                client = self.peer(hub.serve_peer, handshake=False, expect_rejection=True)
                client.sendall(handshake)
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(client.recv(1), b'')
        client = self.peer(hub.serve_peer)
        self.assertEqual(read_payload(client), b''.join(frame.fields))

    def test_slow_reader_has_bounded_backlog_while_fast_reader_gets_every_frame(self):
        hub = self.hub(9)
        slow = self.peer(hub.serve_peer, send_buffer=4096)
        fast = self.peer(hub.serve_peer)
        first = snapshot(9, 1, 1)
        hub.publish(first)
        self.assertEqual(read_exact(slow, 8), struct.pack('>Q', 320008))
        self.assertEqual(read_payload(fast), b''.join(first.fields))
        # The slow socket now has part of the first 320 kB frame in flight.
        # Read the fast socket in lockstep to rule out producer-side scheduling loss.
        last = 40
        for seq in range(2, last + 1):
            frame = snapshot(9, seq, seq)
            hub.publish(frame)
            self.assertEqual(read_payload(fast), b''.join(frame.fields))
        self.assertEqual(read_exact(slow, 320008), b''.join(first.fields))
        seen = [struct.unpack_from('<i', read_payload(slow), -8)[0]
                for _ in range(HostedPublications.queue_depth)]
        self.assertEqual(seen, list(range(last - HostedPublications.queue_depth + 1, last + 1)))

    def test_invalidate_skips_a_candidate_held_in_the_readiness_check(self):
        hub = self.hub(14)
        entered = threading.Event()
        release = threading.Event()

        def ready():
            entered.set()
            return release.wait(3)

        client = self.peer(lambda server: hub.serve_peer(server, ready=ready))
        try:
            hub.publish(snapshot(14, 9, 1))
            self.assertTrue(entered.wait(2), 'The native sender did not request readiness')
            hub.invalidate()
            successor = snapshot(14, 9, 2)
            hub.publish(successor)
        finally:
            release.set()
        self.assertEqual(read_payload(client), b''.join(successor.fields))

    def test_retirement_interrupts_partial_frame_and_new_identity_seeds_cleanly(self):
        hub = self.hub(9)
        old = self.peer(hub.serve_peer, send_buffer=4096)
        retired = snapshot(9, 8, 1)
        hub.publish(retired)
        self.assertEqual(read_exact(old, 8), struct.pack('>Q', 320008))
        hub.close()
        successor = self.hub(9)
        fresh = snapshot(9, 8, 2)
        successor.publish(fresh)
        received = bytearray()
        while chunk := old.recv(65536):
            received.extend(chunk)
        self.assertLess(len(received), 320008)
        self.assertEqual(received, b''.join(retired.fields)[:len(received)])
        new_client = self.peer(successor.serve_peer)
        self.assertEqual(read_payload(new_client), b''.join(fresh.fields))

    def test_host_routes_all_six_info_ports_and_retires_a_recreated_camera(self):
        temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=temp,
            SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_EYE_ENABLED='1'))
        runtime = SimpleNamespace()
        runtime.attach_hosted_eye = lambda engine: setattr(runtime, 'eye', engine)
        runtime.attach_hosted_facial = lambda engine: setattr(runtime, 'facial', engine)
        host = RuntimeHost(SimpleNamespace(runtime=runtime, state=SimpleNamespace(value='streaming')),
                           module_types=KINDS, callback_backend='rust', registry_backend='rust')
        port, _ = host.start(0, 0)
        self.stack.callback(host.close)
        wire = WireClient(port, os.getpid())
        self.stack.callback(wire.close)
        self.assertEqual(wire.register(), 0)

        def create(kind):
            status, handle = wire.create(kind)
            self.assertEqual(status, 0)
            for command in (Command.INITIALIZE, Command.START):
                self.assertEqual(wire.command(command, handle), 0)
            return handle

        def connect(handle):
            status, record = wire.info(handle)
            self.assertEqual(status, 0)
            port, = struct.unpack_from('<H', record, 12)
            peer = self.stack.enter_context(socket.create_connection(('127.0.0.1', port), timeout=3))
            subscribe(peer)
            return peer

        handles = {kind: create(kind) for kind in KINDS}
        for kind in KINDS:
            engine = runtime.eye if kind in (11, 12, 14) else runtime.facial
            self.assertIsInstance(engine.callback_publications(kind), NativeModulePublications)
        for camera, predictor in ((9, 10), (9, 15), (11, 12), (11, 14)):
            self.assertEqual(wire.request(16, handles[camera], handles[predictor], 1)[0], 0)
        peers = {kind: connect(handle) for kind, handle in handles.items() if kind not in (14, 15)}
        raw_eye = (.95, .4, .6, .2, .3)
        seq = 7
        runtime.eye.feed(sample(seq), bytes([seq]) * 20000, raw_eye, sequence=seq,
                         timestamp_ms=seq * 8, gaze_time=.01, published_ns=time.monotonic_ns())
        runtime.facial.feed(bytes([seq]) * 320000, raw_sample(seq), timestamp_ms=seq * 16,
                            published_ns=time.monotonic_ns())
        # These first subscribers arrive after the predictor has published.
        for kind in (14, 15):
            peers[kind] = connect(handles[kind])
        for kind in KINDS:
            with self.subTest(kind=kind):
                status, polled = wire.output(handles[kind], range(3 if kind == 9 else 4))
                self.assertEqual(status, 0)
                self.assertEqual(read_payload(peers[kind]), polled)

        old_handle = handles[11]
        self.assertEqual(wire.command(Command.DESTROY, old_handle), 0)
        replacement = create(11)
        self.assertNotEqual(replacement, old_handle)
        current = connect(replacement)
        self.assertEqual(peers[11].recv(1), b'')
        runtime.eye.feed(sample(seq), None, None, sequence=seq, timestamp_ms=seq * 8,
                         gaze_time=.02, published_ns=time.monotonic_ns())
        status, metadata = wire.output(replacement, (1, 2, 3))
        self.assertEqual(status, 0)
        self.assertEqual(read_payload(current), bytes(20000) + metadata)
        self.assertEqual(wire.output(replacement, (0,)), (13, b''))


if __name__ == '__main__':
    unittest.main()
