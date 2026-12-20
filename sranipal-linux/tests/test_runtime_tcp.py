import socket
import struct
import threading
import unittest

from sranipal_linux.runtime_protocol import context_registration
from sranipal_linux.runtime_tcp import open_registration


class RuntimeTCPTests(unittest.TestCase):
    def acknowledge_destroy(self, conn, reader, sequence):
        size, = struct.unpack(">Q", reader.read(8))
        self.assertEqual(size, 18)
        tag = reader.read(4)
        self.assertEqual(reader.read(14), struct.pack("<I5H", 55, sequence, 2, 0, 0, 0))
        conn.sendall(struct.pack(">Q", 10) + tag + struct.pack("<Hi", sequence, 0))

    def test_master_registration_over_tcp(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            listener.settimeout(2)
            observed = []
            def serve():
                conn, _ = listener.accept()
                with conn, conn.makefile('rb') as reader:
                    conn.settimeout(2)
                    observed.append(reader.read(8))
                    conn.sendall(bytes.fromhex('0053500000310000'))
                    size, = struct.unpack('>Q', reader.read(8))
                    identity = reader.read(4)
                    observed.append(reader.read(size - 4))
                    # Drop an unrelated transport response before the matching one.
                    for tag in (bytes(4), identity):
                        conn.sendall(struct.pack('>Q', 10) + tag + struct.pack('<Hi', 1, 0))
                    self.acknowledge_destroy(conn, reader, 2)
                    observed.append(reader.read(1))
            worker = threading.Thread(target=serve)
            worker.start()
            try:
                with open_registration(listener.getsockname()[1], 55, 'linux') as client:
                    self.assertEqual(client.connect(), 0)
                    self.assertEqual(client.connect(), 0)
                with self.assertRaises(ConnectionError):
                    client.connect()
            finally:
                worker.join(3)
            self.assertEqual(observed, [bytes.fromhex('0053500000300000'),
                                        context_registration(55, 1, 'linux'), b''])

    def test_alive_probe_after_partial_master_reply(self):
        from concurrent.futures import ThreadPoolExecutor

        def exchange(listener, handle):
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as reader:
                conn.settimeout(3)
                self.assertEqual(reader.read(8), bytes.fromhex("0053500000300000"))
                conn.sendall(bytes.fromhex("0053500000310000"))
                size, = struct.unpack(">Q", reader.read(8))
                tag = reader.read(4)
                handle(conn, reader, tag, reader.read(size - 4))

        def partial(conn, reader, tag, payload):
            self.assertEqual(payload, context_registration(55, 1, "linux"))
            conn.sendall(b"\0\0")
            self.assertEqual(reader.read(1), b"")

        def accepted(conn, reader, tag, payload):
            self.assertEqual(payload, context_registration(55, 2, "linux"))
            conn.sendall(struct.pack(">Q", 10) + tag + struct.pack("<Hi", 2, 0))
            self.acknowledge_destroy(conn, reader, 3)

        for healthy in (True, False):
            with self.subTest(healthy=healthy), socket.socket() as master, socket.socket() as alive:
                for listener in (master, alive):
                    listener.bind(("127.0.0.1", 0))
                    listener.listen()
                    listener.settimeout(3)

                def master_peer():
                    exchange(master, partial)
                    if healthy:
                        exchange(master, accepted)

                def probe(conn, reader, tag, payload):
                    self.assertEqual(payload, b"Are you alive?")
                    if healthy:
                        conn.sendall(struct.pack(">Q", 4) + tag)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    workers = [pool.submit(master_peer), pool.submit(exchange, alive, probe)]
                    with open_registration(master.getsockname()[1], 55, "linux", timeout=.2,
                                           alive_port=alive.getsockname()[1]) as client:
                        self.assertEqual(client.connect(), 1022 if healthy else 1036)
                        if healthy:
                            self.assertEqual(client.connect(), 0)
                        else:
                            with self.assertRaises(ConnectionError):
                                client.connect()
                    for worker in workers:
                        worker.result()
