"""Native accepted-peer transport for the SDK master and liveness ports."""
import ctypes as C
from contextlib import contextmanager
import errno
from functools import lru_cache
import math
import os

from .rust_library import default_library, load_library


class _Packet(C.Structure):
    _fields_ = [('data', C.c_void_p), ('length', C.c_size_t)]


@lru_cache(maxsize=4)
def _library(path):
    try:
        lib = load_library(path)
        lib.srl_master_transport_abi_version.argtypes = []
        lib.srl_master_transport_abi_version.restype = C.c_uint32
        if lib.srl_master_transport_abi_version() != 1:
            raise RuntimeError('Unsupported Rust SDK transport ABI')
        for name, arguments in {
            'peer_open': [C.c_int32, C.c_int64, C.POINTER(C.c_uint64)],
            'peer_next': [C.c_uint64, C.POINTER(_Packet)],
            'peer_reply': [C.c_uint64, C.c_char_p, C.c_size_t],
            'peer_close': [C.c_uint64],
            'serve_alive': [C.c_int32, C.c_int64],
        }.items():
            function = getattr(lib, 'srl_master_' + name)
            function.argtypes = arguments
            function.restype = C.c_int32
        from .rust_sdk_endpoint import configure_listener
        configure_listener(lib)
        lib.srl_master_announcement_abi_version.argtypes = []
        lib.srl_master_announcement_abi_version.restype = C.c_uint32
        if lib.srl_master_announcement_abi_version() != 1:
            raise RuntimeError('Unsupported Rust SDK port announcement ABI')
        lib.srl_master_announcement_open.argtypes = [C.c_char_p, C.c_size_t, C.c_uint32, C.c_uint16,
                                                     C.c_uint16, C.POINTER(C.c_uint64)]
        lib.srl_master_announcement_open.restype = C.c_int32
        lib.srl_master_announcement_close.argtypes = [C.c_uint64]
        lib.srl_master_announcement_close.restype = C.c_int32
        return lib
    except (OSError, AttributeError) as error:
        raise RuntimeError(f'Cannot load Rust SDK transport from {path}. Build with cargo build '
                           '--manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi') from error


def sdk_transport_backend(selected=None):
    name = os.environ.get('SRANIPAL_LINUX_SDK_TRANSPORT', 'python') if selected is None else selected
    if name == 'rust':
        _library(str(default_library()))
    elif name != 'python':
        raise ValueError('SRANIPAL_LINUX_SDK_TRANSPORT must be python or rust')
    return name


def _timeout_ns(connection):
    timeout = connection.gettimeout()
    return -1 if timeout is None else min(math.ceil(timeout * 1_000_000_000), (1 << 63) - 1)


def _check(code):
    if code == 0:
        return
    if code < 0:
        raise OSError(-code, os.strerror(-code))
    if code in (1, 6):
        raise ValueError('Invalid SDK transport request or peer state')
    if code == 7:
        raise TimeoutError('SDK connection timed out')
    if code == 9:
        raise ConnectionError('Truncated SDK transport frame')
    if code == 10:
        raise BlockingIOError(errno.EWOULDBLOCK, 'SDK connection would block')
    if code == 4:
        raise OSError(errno.ENOMEM, 'Cannot allocate SDK connection resources')
    if code == 8:
        raise OSError(errno.EIO, 'SDK connection I/O failed')
    raise RuntimeError(f'Rust SDK transport failed with status {code}')


class RustMasterTransport:
    def __init__(self):
        self._lib = _library(str(default_library()))

    def bind_endpoint(self, port, handler, *, backlog):
        from .rust_sdk_endpoint import NativeSdkEndpoint
        return NativeSdkEndpoint(self._lib, port, handler, backlog)

    @contextmanager
    def announce(self, family, ports):
        from .frames import frame_directory
        directory = os.fsencode(frame_directory())
        families = {'eye': 1, 'lip': 2}
        if (family not in families or len(ports) != 2 or ports[0] == ports[1] or
                any(type(port) is not int or not 0 < port <= 65535 for port in ports)):
            raise ValueError('Expected an eye or lip service and distinct bound SDK ports')
        lease = C.c_uint64()
        _check(self._lib.srl_master_announcement_open(directory, len(directory), families[family],
                                                     *ports, C.byref(lease)))
        try:
            yield
        finally:
            _check(self._lib.srl_master_announcement_close(lease))

    def serve_context_connection(self, connection, requests):
        peer = C.c_uint64()
        _check(self._lib.srl_master_peer_open(connection.fileno(), _timeout_ns(connection), C.byref(peer)))
        try:
            packet = _Packet()
            while True:
                code = self._lib.srl_master_peer_next(peer, C.byref(packet))
                if code == 2:
                    return
                _check(code)
                # The native receive buffer belongs to this peer until its next operation.
                request = C.string_at(packet.data, packet.length)
                reply = requests.handle(request)
                if not isinstance(reply, bytes):
                    reply = memoryview(reply).tobytes()
                _check(self._lib.srl_master_peer_reply(peer, reply, len(reply)))
        finally:
            _check(self._lib.srl_master_peer_close(peer))

    def serve_alive_connection(self, connection):
        _check(self._lib.srl_master_serve_alive(connection.fileno(), _timeout_ns(connection)))


def serve_context_connection(connection, requests):
    RustMasterTransport().serve_context_connection(connection, requests)


def serve_alive_connection(connection):
    RustMasterTransport().serve_alive_connection(connection)
