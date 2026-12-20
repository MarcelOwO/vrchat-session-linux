"""Facial event framing, ownership and bounded delivery; temporary paths only."""
from dataclasses import replace
import errno
import hashlib
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from sranipal_linux import facial_input as transport
from sranipal_linux.facial_input import FacialInput, FacialInputClient, FacialInputServer


IMAGE = bytes(transport.IMAGE_BYTES)
RAW = tuple(i / 32 for i in range(30))


class FragmentedSocket:
    def __init__(self, payload, fragment=3):
        self.payload = bytearray(payload)
        self.fragment = fragment

    def settimeout(self, value):
        self.timeout = value

    def recv(self, size):
        take = min(size, self.fragment, len(self.payload))
        result = bytes(self.payload[:take])
        del self.payload[:take]
        return result


class FacialInputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def server(self, source='camera-serial'):
        server = FacialInputServer(source, directory=self.tmp.name)
        try:
            server.start()
        except PermissionError as error:
            if error.errno == errno.EPERM:
                self.skipTest('Sandbox denies temporary Unix sockets')
            raise
        self.addCleanup(server.close)
        return server

    def client(self, callback, on_disconnect=None):
        client = FacialInputClient(callback, directory=self.tmp.name, on_disconnect=on_disconnect)
        self.addCleanup(client.close)
        client.start()
        return client

    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail('Timed out waiting for temporary transport state')
            threading.Event().wait(.005)

    def publish(self, server, *, generation=None, timestamp=12):
        return server.publish(IMAGE, RAW, timestamp_ms=timestamp, published_ns=time.monotonic_ns(),
                              generation=server.generation if generation is None else generation)

    def event(self, **options):
        event = FacialInput(b'p' * 16, b's' * 32, 0, 1, -17, 100, IMAGE, RAW)
        return replace(event, **options)

    def queued_server(self):
        # Exercise producer queue semantics without opening a socket/thread.
        server = FacialInputServer('fixture', directory=self.tmp.name)
        server._started = True
        peer = transport._Peer(None)
        peer.ready = True
        server._peers.add(peer)
        return server, peer

    def test_publish_snapshots_once_and_bounded_queue_drops_oldest(self):
        server, peer = self.queued_server()
        image = bytearray(IMAGE)
        raw = list(RAW)
        self.assertTrue(server.publish(image, raw, timestamp_ms=-1, published_ns=100, generation=0))
        image[0] = 99
        raw[0] = 77
        first = transport._decode_input(peer.pending[0][4:])
        self.assertEqual(first.image[0], 0)
        self.assertEqual(first.raw[0], 0)
        self.assertEqual(first.source_id, hashlib.sha256(b'fixture').digest())
        for index in range(2, 6):
            server.publish(IMAGE, RAW, timestamp_ms=index, published_ns=100 + index, generation=0)
        self.assertEqual([transport._decode_input(row[4:]).index for row in peer.pending], [4, 5])
        self.assertEqual(server.snapshot()['queue_drops'], 3)
        self.assertEqual(server.next_generation(), 1)
        self.assertFalse(peer.pending)
        self.assertEqual(server.snapshot()['generation_drops'], 2)
        self.assertFalse(server.publish(IMAGE, RAW, timestamp_ms=0, published_ns=110, generation=0))
        self.assertEqual(server.snapshot()['index'], 5)
        server.publish(IMAGE, RAW, timestamp_ms=0, published_ns=111, generation=1)
        self.assertEqual(transport._decode_input(peer.pending[0][4:]).index, 6)
        peer.socket = Mock()
        server.retire_generation()
        server.retire_generation()
        self.assertFalse(peer.pending)
        self.assertEqual(server.snapshot()['generation_drops'], 3)
        peer.socket.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        self.assertFalse(server.publish(IMAGE, RAW, timestamp_ms=1, published_ns=112, generation=1))
        self.assertEqual(server.snapshot()['index'], 6)

    def test_publish_rejects_invalid_metadata_and_raw_without_committing(self):
        server, peer = self.queued_server()
        valid = dict(image=IMAGE, raw=RAW, timestamp_ms=0, published_ns=100, generation=0)
        for changes in ({'image': b'x'}, {'raw': RAW[:-1]}, {'raw': (float('nan'),) + RAW[1:]},
                        {'raw': (-1.,) + RAW[1:]}, {'raw': (1e100,) + RAW[1:]},
                        {'timestamp_ms': 1 << 31}, {'timestamp_ms': True},
                        {'published_ns': -1}, {'generation': 1 << 64}):
            with self.subTest(changes=tuple(changes)):
                with self.assertRaises((ValueError, TypeError)):
                    server.publish(**(valid | changes))
        self.assertEqual(server.snapshot()['index'], 0)
        self.assertFalse(peer.pending)
        server._started = False
        with self.assertRaises(RuntimeError):
            server.publish(**valid)

    def test_decoder_checks_fixed_length_index_and_float32_values(self):
        server, peer = self.queued_server()
        server.publish(IMAGE, RAW, timestamp_ms=-17, published_ns=100, generation=0)
        packet = peer.pending[0]
        self.assertEqual(struct.unpack_from('<I', packet)[0], transport._PAYLOAD_BYTES)
        event = transport._decode_input(packet[4:])
        self.assertEqual(event.timestamp_ms, -17)
        self.assertEqual(event.raw, RAW)
        for body in (packet[4:-1], packet[4:] + b'x'):
            with self.assertRaises(ValueError):
                transport._decode_input(body)
        invalid = bytearray(packet[4:])
        struct.pack_into('<Q', invalid, 56, 0)
        with self.assertRaisesRegex(ValueError, 'index'):
            transport._decode_input(invalid)
        invalid = bytearray(packet[4:])
        struct.pack_into('<f', invalid, transport._HEADER.size + transport.IMAGE_BYTES, float('inf'))
        with self.assertRaisesRegex(ValueError, 'model'):
            transport._decode_input(invalid)

    def test_fragmented_reads_eof_and_total_deadline(self):
        stop = threading.Event()
        self.assertEqual(transport._receive_exact(FragmentedSocket(b'abcdefgh'), 8, stop), b'abcdefgh')
        with self.assertRaises(EOFError):
            transport._receive_exact(FragmentedSocket(b'abc'), 4, stop)
        with patch.object(transport.time, 'monotonic', side_effect=[0., .1, .6]):
            with self.assertRaises(TimeoutError):
                transport._receive_exact(FragmentedSocket(b'abc', fragment=1), 3, stop)
        stop.set()
        with self.assertRaises(ConnectionAbortedError):
            transport._receive_exact(FragmentedSocket(b'abc'), 3, stop)

    def test_same_uid_is_required_for_both_shared_peer_checks(self):
        peer = Mock()
        peer.getsockopt.return_value = struct.pack('3i', 123, os.getuid(), 456)
        transport._same_user(peer)
        peer.getsockopt.return_value = struct.pack('3i', 123, os.getuid() + 1, 456)
        with self.assertRaises(PermissionError):
            transport._same_user(peer)

    def test_client_enforces_order_and_counts_gaps_across_reconnect(self):
        received = []
        client = FacialInputClient(received.append, directory=self.tmp.name)
        with patch.object(transport.time, 'monotonic_ns', return_value=100):
            client._deliver(self.event())
            client._deliver(self.event(index=3, generation=1))
            for event in (self.event(index=3, generation=1), self.event(index=4, generation=0),
                          self.event(index=4, generation=1, source_id=b'x' * 32),
                          self.event(index=4, generation=1, producer_id=b'n' * 16)):
                with self.assertRaises(ValueError):
                    client._deliver(event)
            client._connection_identity = None
            with self.assertRaises(ValueError):
                client._deliver(self.event(index=2, generation=1))
            client._deliver(self.event(index=4, generation=2))
        self.assertEqual([event.index for event in received], [1, 3, 4])
        self.assertEqual(client.snapshot()['dropped_index_gaps'], 1)

    def test_client_rejects_stale_future_and_backward_timestamps(self):
        callback = Mock()
        client = FacialInputClient(callback, directory=self.tmp.name)
        with patch.object(transport.time, 'monotonic_ns', return_value=transport.DEFAULT_MAX_AGE_NS + 200):
            for stamp in (0, transport.DEFAULT_MAX_AGE_NS + 201):
                with self.assertRaises(ValueError):
                    client._deliver(self.event(published_ns=stamp))
            self.assertEqual(client.snapshot()['stale_inputs'], 2)
            client._deliver(self.event(published_ns=300))
            with self.assertRaises(ValueError):
                client._deliver(self.event(index=2, published_ns=250))
        callback.assert_called_once()

    def test_temporary_event_socket_has_no_initial_replay_and_delivers_generations(self):
        server = self.server()
        self.publish(server)
        received = []
        client = self.client(received.append)
        self.wait_for(lambda: client.connected and server.snapshot()['clients'] == 1)
        self.assertEqual(received, [])
        self.publish(server, timestamp=-21)
        self.wait_for(lambda: len(received) == 1)
        self.assertEqual((received[0].index, received[0].timestamp_ms), (2, -21))
        self.assertEqual(received[0].image, IMAGE)
        generation = server.next_generation()
        self.publish(server, generation=generation)
        self.wait_for(lambda: len(received) == 2)
        self.assertEqual(received[1].generation, 1)
        self.assertEqual(received[1].producer_id, received[0].producer_id)
        self.assertEqual(client.snapshot()['delivered'], 2)

    def test_reconnect_uses_new_producer_identity_and_not_old_replay(self):
        server = self.server()
        received, disconnected = [], threading.Event()
        client = self.client(received.append, disconnected.set)
        self.wait_for(lambda: client.connected and server.snapshot()['clients'] == 1)
        self.publish(server)
        self.wait_for(lambda: len(received) == 1)
        server.close()
        self.assertTrue(disconnected.wait(2))
        replacement = self.server()
        self.wait_for(lambda: client.connected and replacement.snapshot()['clients'] == 1)
        self.assertEqual(len(received), 1)
        self.publish(replacement)
        self.wait_for(lambda: len(received) == 2)
        self.assertNotEqual(received[0].producer_id, received[1].producer_id)
        self.assertEqual(received[0].source_id, received[1].source_id)
        self.assertEqual([event.index for event in received], [1, 1])

    def test_callback_failure_disconnects_and_is_observable_without_replay(self):
        server = self.server()
        calls, disconnected = [], threading.Event()
        def callback(event):
            calls.append(event.index)
            if len(calls) == 1:
                raise RuntimeError('synthetic callback failure')
        client = self.client(callback, disconnected.set)
        self.wait_for(lambda: client.connected and server.snapshot()['clients'] == 1)
        self.publish(server)
        self.assertTrue(disconnected.wait(2))
        self.assertEqual(client.snapshot()['callback_errors'], 1)
        self.assertIn('synthetic callback failure', client.snapshot()['last_error'])
        self.wait_for(lambda: client.snapshot()['connections'] >= 2 and server.snapshot()['clients'] == 1)
        self.assertEqual(calls, [1])
        self.publish(server)
        self.wait_for(lambda: len(calls) == 2)
        self.assertEqual(calls, [1, 2])

    def test_endpoint_lock_rejects_duplicate_and_cleanup_preserves_replacement_file(self):
        server = self.server()
        second = FacialInputServer('other', directory=self.tmp.name)
        self.addCleanup(second.close)
        with self.assertRaises(BlockingIOError):
            second.start()
        server.path.unlink()
        server.path.write_bytes(b'not the owned socket')
        server.close()
        self.assertEqual(server.path.read_bytes(), b'not the owned socket')
        with self.assertRaises(OSError):
            second.start()
        self.assertEqual(server.path.read_bytes(), b'not the owned socket')

    def test_untrusted_directory_and_socket_path_are_rejected_before_connect(self):
        client = FacialInputClient(lambda _: None, directory=self.tmp.name)
        client.path.write_bytes(b'not a socket')
        with self.assertRaises(PermissionError):
            client._connect()
        os.chmod(self.tmp.name, 0o777)
        with self.assertRaises(PermissionError):
            client._connect()
        os.chmod(self.tmp.name, 0o700)

    def test_server_rejects_wrong_model_handshake_and_limits_pending_peers(self):
        server = self.server()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(1)
            peer.connect(str(server.path))
            invalid = bytearray(transport._HANDSHAKE)
            invalid[8] ^= 1
            peer.sendall(invalid)
            self.assertEqual(peer.recv(1), b'')
        self.wait_for(lambda: server.snapshot()['peer_count'] == 0)
        self.assertIn('model identity', server.snapshot()['last_error'])
        peers = []
        try:
            with patch.object(transport, '_IO_TIMEOUT', 3.):
                for _ in range(4):
                    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    peers.append(peer)
                    peer.settimeout(1)
                    peer.connect(str(server.path))
                self.wait_for(lambda: server.snapshot()['peer_count'] == 4)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as extra:
                    extra.settimeout(1)
                    extra.connect(str(server.path))
                    self.assertEqual(extra.recv(1), b'')
                self.assertEqual(server.snapshot()['rejected_clients'], 1)
                server.close()
                self.assertEqual(server.snapshot()['peer_count'], 0)
        finally:
            for peer in peers:
                peer.close()

    def test_only_inode_recorded_stale_socket_is_reclaimed(self):
        # Build a crashed predecessor's socket and lock record, without a
        # running listener/thread or any path outside this test directory.
        path = Path(self.tmp.name) / 'facial-input.sock'
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
                stale.bind(str(path))
        except PermissionError as error:
            if error.errno == errno.EPERM:
                self.skipTest('Sandbox denies temporary Unix sockets')
            raise
        info = path.lstat()
        record = transport.EyeParameterServer._socket_record(info)
        lock = path.with_name('.facial-input.sock.lock')
        lock.write_bytes(record)
        os.chmod(lock, 0o600)
        server = self.server()
        self.assertTrue(server.snapshot()['running'])
        self.assertEqual(lock.read_bytes(), server._socket_record(path.lstat()))
        server.close()
        self.assertFalse(path.exists())
