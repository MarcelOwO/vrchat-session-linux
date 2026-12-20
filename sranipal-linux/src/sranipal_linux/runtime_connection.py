"""Recovered SDK context-creation policy, independent of the IPC backend.

This implements the original export's branching, not ViveSR's Windows IPC.
An actual backend must establish a runtime context; frame presence is not a
substitute. The native export remains absent until that backend is integrated.
"""
from typing import Protocol


def _status(value):
    if type(value) is not int or not -(1<<31)<=value<1<<32:
        raise ValueError('Expected a 32-bit context result')
    value &= 0xffffffff
    return value if value<0x80000000 else value-(1<<32)


def context_info_from_pointer(pointer):
    """ViveSR_GetContextInfo's observed result: zero if its context exists."""
    if type(pointer) is not int or not 0<=pointer<1<<64:
        raise ValueError('Expected a uint64 context pointer')
    return 0 if pointer else -1


class ContextBackend(Protocol):
    def get_context_info(self,kind: int) -> int: ...
    def create_context(self,name: str,option: int) -> int: ...
    def destroy_context(self) -> int: ...
    def create_module(self, module_type: int): ...
    def get_module_info(self, module_id: int): ...
    def module_command(self, command, module_id: int) -> int: ...
    def link_modules(self, source, destination, mode) -> int: ...


class RuntimeConnection:
    """Source SDK policy for one serialized client context.

    A failed create leaves the SDK flag unchanged, even when it was already
    true. Every call queries the backend. A zero query result suppresses create
    only after a previous successful create. No module is initialized here.
    Thread synchronization and backend ownership belong to the caller, as they
    do not occur inside the observed Windows export.
    """
    def __init__(self,backend: ContextBackend):
        self.backend=backend
        self._created=False

    @property
    def created(self):return self._created

    def connect(self):
        status=_status(self.backend.get_context_info(0))
        if status==0 and self._created:return 0
        status=_status(self.backend.create_context('',0))
        if status==0:self._created=True
        return status

    def create_module(self, module_type):
        if not self._created:
            return -2, None
        return self.backend.create_module(module_type)

    def get_module_info(self, module_id):
        if not self._created:
            return -2, None
        return self.backend.get_module_info(module_id)

    def module_command(self, command, module_id):
        if not self._created:
            return -2
        return self.backend.module_command(command, module_id)

    def link_modules(self, source, destination, mode=1):
        if not self._created:
            return -2
        return self.backend.link_modules(source, destination, mode)

    def disconnect(self):
        try:
            return _status(self.backend.destroy_context())
        finally:
            self._created = False


class RegistrationTransport(Protocol):
    """One connected, exclusively owned client channel with bounded reads."""

    def send_request(self, packet: bytes) -> None: ...
    def receive_callback(self, deadline: float) -> bytes: ...


class RegistrationBackend:
    """Register on an established channel using the recovered request and reply.

    receive_callback supplies the message at the ViveSR receive callback
    boundary. Its deadline is an absolute monotonic time. Opening the master
    and alive channels belongs to the transport implementation.
    """

    def __init__(self, transport, process_id, version, *, timeout=1.0, recover_timeout=None):
        import math
        import threading
        from .runtime_protocol import RuntimeRequestIds, context_registration

        context_registration(process_id, 0, version)
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Expected a finite positive registration timeout')
        self.recover_timeout = recover_timeout
        self.transport = transport
        self.process_id = process_id
        self.version = version
        self.timeout = timeout
        self.ids = RuntimeRequestIds()
        self._lock = threading.Lock()
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True

    def get_context_info(self, kind):
        return -1 if self._closed else 0

    def create_context(self, name, option):
        from .runtime_protocol import context_registration

        if name != '' or option != 0:
            raise ValueError('Unsupported registration arguments')
        with self._lock:
            if self._closed:
                raise ConnectionError('Registration channel is unavailable')
            sequence = self.ids.next()
            packet = context_registration(self.process_id, sequence, self.version)
            return self._exchange(packet, sequence)[0]

    def destroy_context(self):
        from .runtime_protocol import RuntimeRequestHeader

        with self._lock:
            if self._closed:
                return 0
            sequence = self.ids.next()
            packet = RuntimeRequestHeader(self.process_id, sequence, 2).encode()
            try:
                return self._exchange(packet, sequence)[0]
            finally:
                self._closed = True

    def create_module(self, module_type):
        import struct
        from .runtime_protocol import RuntimeRequestHeader
        if type(module_type) is not int or not -(1 << 31) <= module_type < (1 << 31):
            raise ValueError("Expected a signed 32-bit module type")

        def decode_id(payload):
            if len(payload) != 4:
                raise ValueError("Expected a four-byte module ID")
            return struct.unpack("<i", payload)[0]

        with self._lock:
            if self._closed:
                return -2, None
            sequence = self.ids.next()
            header = RuntimeRequestHeader(self.process_id, sequence, 10, module_type & 0xffff)
            return self._exchange(header.encode(), sequence, decode=decode_id)

    def get_module_info(self, module_id):
        from .runtime_protocol import module_info_request, ModuleInfo
        with self._lock:
            if self._closed:
                return -2, None
            sequence = self.ids.next()
            packet = module_info_request(self.process_id, sequence, module_id)
            return self._exchange(packet, sequence, decode=ModuleInfo)

    def module_command(self, command, module_id):
        from .runtime_protocol import module_command_request
        with self._lock:
            if self._closed:
                return -2
            sequence = self.ids.next()
            packet = module_command_request(self.process_id, sequence, command, module_id)
            return self._exchange(packet, sequence)[0]

    def link_modules(self, source, destination, mode):
        from .runtime_protocol import module_link_request
        with self._lock:
            if self._closed:
                return -2
            sequence = self.ids.next()
            packet = module_link_request(self.process_id, sequence, source, destination, mode)
            return self._exchange(packet, sequence)[0]

    def _exchange(self, packet, sequence, *, decode=None):
        import time
        from .runtime_protocol import registration_reply

        deadline = time.monotonic() + self.timeout
        sent = False
        try:
            self.transport.send_request(packet)
            sent = True
            while time.monotonic() < deadline:
                reply = self.transport.receive_callback(deadline)
                if time.monotonic() >= deadline:
                    raise TimeoutError('Runtime registration reply arrived after its deadline')
                status = registration_reply(reply, sequence)
                if status is not None:
                    return status, decode(reply[6:]) if decode else None
            raise TimeoutError('Runtime registration timed out')
        except TimeoutError:
            self._closed = True
            if not sent or self.recover_timeout is None:
                raise
            status = self.recover_timeout()
            if status == 1022:
                self._closed = False
            return status, None
        except (OSError, ValueError):
            # An ambiguous registration cannot safely reuse this channel.
            self._closed = True
            raise
