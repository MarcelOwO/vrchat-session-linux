"""Single-flight nanomsg REQ over loopback TCP for ViveSR runtime registration."""
import math
import secrets
import socket
import struct
import time
from contextlib import ExitStack, contextmanager

from .runtime_connection import RegistrationBackend, RuntimeConnection


class RuntimeRequestChannel:
    def __init__(self, port, timeout):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Expected a TCP port")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected a positive finite timeout")
        self.timeout = timeout
        self.counter = secrets.randbits(31)
        self.pending = None
        deadline = time.monotonic() + timeout
        self.socket = socket.create_connection(("127.0.0.1", port), timeout)
        try:
            self.socket.sendall(bytes.fromhex("0053500000300000"))
            if self._read(8, deadline) != bytes.fromhex("0053500000310000"):
                raise ValueError("Expected a nanomsg REP peer")
        except BaseException:
            self.close()
            raise

    def close(self):
        self.socket.close()

    def _read(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Runtime receive deadline expired")
            self.socket.settimeout(remaining)
            chunk = self.socket.recv(min(size - len(data), 65536))
            if not chunk:
                raise ConnectionError("Runtime closed the request channel")
            data.extend(chunk)
        return bytes(data)

    def send_request(self, packet):
        if self.pending is not None:
            raise RuntimeError("A runtime request is already pending")
        self.counter = (self.counter + 1) & 0x7fffffff
        self.pending = self.counter | 0x80000000
        self.socket.settimeout(self.timeout)
        self.socket.sendall(struct.pack(">QI", len(packet) + 4, self.pending) + packet)

    def receive_callback(self, deadline):
        if self.pending is None:
            raise ConnectionError("No pending runtime request")
        while True:
            size, = struct.unpack(">Q", self._read(8, deadline))
            if not 4 <= size <= 27600000:
                raise ValueError("Invalid runtime reply length")
            data = self._read(size, deadline)
            request_id, = struct.unpack_from(">I", data)
            if request_id == self.pending:
                self.pending = None
                return data[4:]


class _MasterChannel:
    """Replace a stream after an incomplete frame before the next request."""

    def __init__(self, port, timeout):
        self.port = port
        self.timeout = timeout
        self.channel = RuntimeRequestChannel(port, timeout)

    def send_request(self, packet):
        if self.channel is None:
            self.channel = RuntimeRequestChannel(self.port, self.timeout)
        self.channel.send_request(packet)

    def receive_callback(self, deadline):
        return self.channel.receive_callback(deadline)

    def close(self):
        if self.channel is not None:
            self.channel.close()
            self.channel = None


@contextmanager
def open_registration(port, process_id, version, *, timeout=1.0, alive_port=None):
    """Register on a master port, optionally probing a separate alive port."""
    with ExitStack() as resources:
        master = _MasterChannel(port, timeout)
        resources.callback(master.close)
        recover = None
        if alive_port is not None:
            alive = RuntimeRequestChannel(alive_port, 1.0)
            resources.callback(alive.close)

            def recover():
                # A TCP timeout may split a frame. Retire that stream before
                # another caller can issue a registration with a new sequence.
                master.close()
                try:
                    alive.send_request(b"Are you alive?")
                    alive.receive_callback(time.monotonic() + 1.0)
                except (OSError, ValueError):
                    alive.close()
                    return 1036
                return 1022

        backend = RegistrationBackend(master, process_id, version, timeout=timeout,
                                      recover_timeout=recover)
        resources.callback(backend.close)
        client = RuntimeConnection(backend)
        try:
            yield client
        except BaseException as error:
            if client.created:
                try:
                    result = client.disconnect()
                    if result:
                        error.add_note(f"Runtime disconnect returned {result}")
                except Exception as cleanup_error:
                    error.add_note(f"Runtime disconnect failed: {cleanup_error}")
            raise
        else:
            if client.created:
                result = client.disconnect()
                if result:
                    raise RuntimeError(f"Runtime disconnect returned {result}")
