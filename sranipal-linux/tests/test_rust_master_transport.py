"""Offline SDK master and liveness transport comparisons on private loopback sockets."""
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
import errno
import os
from pathlib import Path
import select
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux import runtime_server
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.rust_library import default_library
from test_hosted_facial import raw_sample
from test_runtime_global_modules import WireClient
from test_rust_hosted_eye_prediction import private_runtime


REQ = bytes.fromhex('0053500000300000')
REP = bytes.fromhex('0053500000310000')


def envelope(identity, data):
    return struct.pack('>Q', 4 + len(data)) + identity + data


def receive(peer, size):
    received = bytearray()
    while len(received) < size:
        data = peer.recv(size - len(received))
        if not data:
            raise EOFError('Peer closed during a reply')
        received.extend(data)
    return bytes(received)


def descriptors_for_socket(peer):
    target = os.readlink(f'/proc/self/fd/{peer.fileno()}')
    matches = []
    for name in os.listdir('/proc/self/fd'):
        try:
            if os.readlink(f'/proc/self/fd/{name}') == target:
                matches.append(int(name))
        except FileNotFoundError:
            pass  # os.listdir's temporary descriptor has closed.
    return sorted(matches)


@contextmanager
def connection(handler, *args, server_timeout=None):
    with ThreadPoolExecutor(max_workers=1) as pool, socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(3)
        with socket.create_connection(listener.getsockname(), timeout=3) as client:
            server, _ = listener.accept()
            with server:
                server.settimeout(server_timeout)
                worker = pool.submit(handler, server, *args)
                try:
                    yield client, server, worker
                finally:
                    # Unblock a failed comparison without waiting for an idle peer.
                    try:
                        server.shutdown(socket.SHUT_RDWR)
                    except OSError as error:
                        if error.errno != errno.ENOTCONN:
                            raise


def implementation(name):
    if name == 'rust':
        from sranipal_linux import rust_master_transport
        return rust_master_transport
    return runtime_server


@unittest.skipUnless(default_library().is_file(), 'Build the release Rust SDK transport first')
class RustMasterTransportTests(unittest.TestCase):
    def test_fragmented_handshake_and_pipelined_requests_preserve_id_and_order(self):
        ids = [bytes.fromhex(s) for s in ('80000000', '815aa5fe', 'ffffffff')]
        requests = [struct.pack('<IHHhhh', 70, 123, 1, 0, 0, 0) + suffix
                    for suffix in (b'', b'\x00v1\x00', b'extended version')]
        replies = [struct.pack('<Hi', 123, value) for value in (0, -2, 1011)]
        for name in ('python', 'rust'):
            with self.subTest(backend=name):
                dispatched = []

                def handle(data):
                    dispatched.append(data)
                    return replies[len(dispatched) - 1]

                packets = [envelope(i, d) for i, d in zip(ids, requests)]
                with connection(implementation(name).serve_context_connection, SimpleNamespace(handle=handle),
                                server_timeout=2) as (client, server, done):
                    blocking = os.get_blocking(server.fileno())
                    client.sendall(REQ[:3])
                    self.assertFalse(select.select([client], [], [], .015)[0])
                    client.sendall(REQ[3:] + packets[0][:5])
                    self.assertEqual(receive(client, 8), REP)
                    client.sendall(packets[0][5:-1])
                    self.assertFalse(select.select([client], [], [], .015)[0])
                    client.sendall(packets[0][-1:] + packets[1] + packets[2])
                    client.shutdown(socket.SHUT_WR)
                    for identity, reply in zip(ids, replies):
                        self.assertEqual(receive(client, 12 + len(reply)), envelope(identity, reply))
                    done.result(timeout=3)
                    self.assertEqual(dispatched, requests)
                    self.assertEqual(os.get_blocking(server.fileno()), blocking)
                    self.assertEqual(descriptors_for_socket(server), [server.fileno()])

    def test_alive_echoes_each_request_identity_and_returns_one_byte(self):
        for name in ('python', 'rust'):
            with self.subTest(backend=name), connection(implementation(name).serve_alive_connection) as (client, server, done):
                probes = [(b'\x80\xff\x00\x80', b''), (b'\xaf\x12\x34\x00', b'\x00alive?\x00')]
                client.sendall(REQ + b''.join(envelope(identity, data) for identity, data in probes))
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(receive(client, 8), REP)
                for identity, _ in probes:
                    self.assertEqual(receive(client, 13), envelope(identity, bytes(1)))
                done.result(timeout=3)
                self.assertTrue(os.get_blocking(server.fileno()))
                self.assertEqual(descriptors_for_socket(server), [server.fileno()])

    def test_incomplete_request_times_out_without_dispatch_or_leaked_descriptor(self):
        for name in ('python', 'rust'):
            with self.subTest(backend=name):
                requests = SimpleNamespace(handle=lambda data: self.fail('Incomplete request was dispatched'))
                with connection(implementation(name).serve_context_connection, requests,
                                server_timeout=.15) as (client, server, done):
                    client.sendall(REQ + struct.pack('>Q', 18) + b'\x80\x01')
                    self.assertEqual(receive(client, 8), REP)
                    self.assertEqual(wait([done], timeout=3).done, {done})
                    with self.assertRaises(TimeoutError):
                        done.result()
                    self.assertFalse(os.get_blocking(server.fileno()))
                    self.assertEqual(descriptors_for_socket(server), [server.fileno()])

    def test_dispatch_error_releases_connection_without_sending_a_reply(self):
        error = RuntimeError('tracking backend has closed')
        def unavailable(_data):
            raise error
        for name in ('python', 'rust'):
            with self.subTest(backend=name), connection(
                    implementation(name).serve_context_connection, SimpleNamespace(handle=unavailable)) as (client, server, done):
                client.sendall(REQ + envelope(b'\x80\0\0\1', bytes(14)))
                self.assertEqual(receive(client, 8), REP)
                self.assertEqual(wait([done], timeout=3).done, {done})
                self.assertIs(done.exception(), error)
                self.assertEqual(descriptors_for_socket(server), [server.fileno()])
                self.assertFalse(select.select([client], [], [], 0)[0])

    def test_shutdown_interrupts_reply_when_reader_stops_consuming(self):
        reply = b'\x5a' * (4 * 1024 * 1024)
        requests = SimpleNamespace(handle=lambda data: reply)
        identity = b'\xbf\x00\x00\xff'
        for name in ('python', 'rust'):
            with self.subTest(backend=name), connection(
                    implementation(name).serve_context_connection, requests) as (client, server, done):
                server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                client.sendall(REQ + envelope(identity, bytes(14)))
                self.assertEqual(receive(client, 8), REP)
                self.assertEqual(receive(client, 12), struct.pack('>Q', len(reply) + 4) + identity)
                self.assertFalse(done.done())
                server.shutdown(socket.SHUT_RDWR)
                self.assertEqual(wait([done], timeout=3).done, {done})
                self.assertIsInstance(done.exception(), OSError)
                self.assertEqual(descriptors_for_socket(server), [server.fileno()])

    def test_host_preserves_active_owner_and_large_preview_on_reconnect(self):
        from sranipal_linux import rust_master_transport
        preview = bytes(range(256)) * 1250
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as owned:
            owned.enter_context(private_runtime(Path(tmp)))
            native = rust_master_transport.RustMasterTransport
            selected = owned.enter_context(patch.object(native, 'serve_context_connection', autospec=True,
                                                        side_effect=native.serve_context_connection))
            bind = owned.enter_context(patch.object(native, 'bind_endpoint', autospec=True,
                                                    side_effect=native.bind_endpoint))
            runtime = SimpleNamespace()
            runtime.attach_hosted_facial = lambda facial: setattr(runtime, 'facial', facial)
            host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=runtime),
                               module_types=(9,), registry_backend='rust', control_backend='rust', callback_backend='rust',
                               output_backend='rust', transport_backend='rust')
            port, _ = host.start(0, 0)
            owned.callback(host.close)
            self.assertEqual(host.transport_backend, 'rust')

            def open_client(pid):
                client = WireClient(port, pid)
                owned.callback(client.close)
                self.assertEqual(client.register(), 0)
                return client

            first, other = open_client(101), open_client(202)
            status, camera = first.create(9)
            self.assertEqual(status, 0)
            self.assertEqual(first.command(11, camera), 0)
            for client in (first, other):
                self.assertEqual(client.command(12, camera), 0)
            first.close()
            self.assertEqual(other.command(13, camera), 0)
            # A disconnected client's PID still owns the camera until explicitly stopped.
            status, info = other.info(camera)
            self.assertEqual(status, 0)
            callback_port, = struct.unpack_from('<H', info, 12)
            self.assertTrue(any(call.args[1] == callback_port for call in bind.call_args_list))
            callback = owned.enter_context(socket.create_connection(('127.0.0.1', callback_port), timeout=3))
            callback.sendall(bytes.fromhex('0053500000210000'))
            self.assertEqual(receive(callback, 8), bytes.fromhex('0053500000200000'))
            runtime.facial.feed(preview, raw_sample(1), timestamp_ms=617, published_ns=time.monotonic_ns())
            status, pixels = other.output(camera, [0] * 8, sequence=0xffff)
            self.assertEqual(status, 0)
            self.assertEqual(pixels, preview * 8)
            size, = struct.unpack('>Q', receive(callback, 8))
            self.assertEqual(size, len(preview) + 8)
            callback_data = receive(callback, size)
            self.assertEqual(callback_data[:-8], preview)
            self.assertEqual(struct.unpack_from('<i', callback_data, size - 4)[0], 617)
            replacement = open_client(101)
            self.assertEqual(replacement.command(13, camera), 0)
            self.assertEqual(other.output(camera, [0]), (-1, b''))
            self.assertEqual(selected.call_count, 3)

    def test_host_close_interrupts_idle_peers_at_different_protocol_stages(self):
        from sranipal_linux import rust_master_transport
        with ExitStack() as owned, ThreadPoolExecutor(max_workers=1) as pool:
            native = rust_master_transport.RustMasterTransport
            alive = owned.enter_context(patch.object(native, 'serve_alive_connection', autospec=True,
                                                     side_effect=native.serve_alive_connection))
            host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), transport_backend='rust')
            master_port, alive_port = host.start(0, 0)
            owned.callback(host.close)
            peers = []
            try:
                for port, tail in ((master_port, b''), (master_port, b'\x00\x00'), (alive_port, b'')):
                    client = socket.create_connection(('127.0.0.1', port), timeout=3)
                    peers.append(client)
                    client.sendall(REQ + tail)
                    self.assertEqual(receive(client, 8), REP)
                stopping = pool.submit(host.close)
                stopping.result(timeout=3)
                for client in peers:
                    self.assertEqual(client.recv(1), b'')
                self.assertIsNone(host.ports)
                self.assertEqual(alive.call_count, 1)
            finally:
                for client in peers:
                    client.close()

    def test_failed_callback_thread_start_releases_port_and_same_master_can_retry(self):
        start_thread = threading.Thread.start
        for name in ('python', 'rust'):
            with self.subTest(backend=name), ExitStack() as owned:
                host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), transport_backend=name)
                port, _ = host.start(0, 0)
                owned.callback(host.close)
                wire = WireClient(port, 504)
                owned.callback(wire.close)
                self.assertEqual(wire.register(), 0)
                status, camera = wire.create(11)
                self.assertEqual(status, 0)
                attempted = []

                def fail_callback(thread):
                    endpoint = getattr(thread._target, '__self__', None)
                    address = getattr(endpoint, 'server_address', None)
                    if address is not None and 9000 <= address[1] < 10000:
                        attempted.append(address)
                        raise RuntimeError('simulated thread start failure')
                    return start_thread(thread)

                with patch.object(threading.Thread, 'start', fail_callback):
                    status, record = wire.info(camera)
                    self.assertEqual(status, 0)
                    self.assertEqual(struct.unpack_from('<H', record, 12)[0], 0)
                self.assertEqual(len(attempted), 1)
                with socket.socket() as probe:
                    # Match both backends so TIME_WAIT from an earlier connection
                    # cannot look like a leaked listener. Require a real listen too.
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    probe.bind(attempted[0])
                    probe.listen(1)
                status, record = wire.info(camera)
                self.assertEqual(status, 0)
                self.assertEqual(struct.unpack_from('<H', record, 12)[0], attempted[0][1])
                with socket.socket() as probe:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    with self.assertRaises(OSError) as occupied:
                        probe.bind(attempted[0])
                    self.assertEqual(occupied.exception.errno, errno.EADDRINUSE)

    def test_listener_bind_failure_rolls_back_and_closed_ports_can_rebind(self):
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), transport_backend='rust')
        self.addCleanup(host.close)
        with socket.socket() as occupied, socket.socket() as candidate:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            candidate.bind(('127.0.0.1', 0))
            master, alive = candidate.getsockname()[1], occupied.getsockname()[1]
            candidate.close()
            with self.assertRaises(OSError) as failed:
                host.start(master, alive)
            self.assertEqual(failed.exception.errno, errno.EADDRINUSE)
            self.assertIsNone(host.ports)
        for pid in (301, 302):
            self.assertEqual(host.start(master, alive), (master, alive))
            client = WireClient(master, pid)
            try:
                self.assertEqual(client.register(), 0)
                host.close()
            finally:
                client.close()
            self.assertIsNone(host.ports)

    def test_listener_slot_limit_is_independent_for_master_and_alive(self):
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), transport_backend='rust')
        master, alive = host.start(0, 0)
        self.addCleanup(host.close)
        with ExitStack() as peers:
            for _ in range(32):
                admitted = peers.enter_context(socket.create_connection(('127.0.0.1', alive), timeout=3))
                admitted.sendall(REQ)
                self.assertEqual(receive(admitted, 8), REP)
            with socket.create_connection(('127.0.0.1', alive), timeout=3) as rejected:
                self.assertEqual(rejected.recv(1), b'')
            independent = WireClient(master, 303)
            peers.callback(independent.close)
            self.assertEqual(independent.register(), 0)
            self.assertEqual(independent.create(11)[0], 0)
            # The 32nd connection remains usable following rejection of the 33rd.
            admitted.sendall(envelope(b'\x80\x01\x02\x03', b'ping'))
            self.assertEqual(receive(admitted, 13), envelope(b'\x80\x01\x02\x03', b'\0'))
            admitted.shutdown(socket.SHUT_WR)
            self.assertEqual(admitted.recv(1), b'')
            deadline = time.monotonic() + 3
            while True:
                with socket.create_connection(('127.0.0.1', alive), timeout=3) as replacement:
                    try:
                        replacement.sendall(REQ)
                        ack = receive(replacement, 8)
                    except (EOFError, ConnectionResetError, BrokenPipeError):
                        if time.monotonic() >= deadline:
                            self.fail('Closed alive connection did not release its admission slot')
                    else:
                        self.assertEqual(ack, REP)
                        break
                time.sleep(.005)

    def test_worker_start_failure_releases_peer_and_listener_continues(self):
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), transport_backend='rust')
        master, _ = host.start(0, 0)
        self.addCleanup(host.close)
        with self.assertLogs('sranipal_linux.rust_sdk_endpoint', level='ERROR'):
            with patch.object(threading.Thread, 'start', side_effect=RuntimeError('no worker available')):
                with socket.create_connection(('127.0.0.1', master), timeout=3) as rejected:
                    self.assertEqual(rejected.recv(1), b'')
            client = WireClient(master, 304)
            self.addCleanup(client.close)
            self.assertEqual(client.register(), 0)
