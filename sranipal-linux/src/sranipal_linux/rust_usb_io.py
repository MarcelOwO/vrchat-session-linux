"""Opt-in native usbfs owner. No opening occurs during import or preflight."""
import ctypes as C
from functools import lru_cache
import math
import struct
import threading
import time
import weakref
from .rust_library import default_library, load_library
from .usb_transport import (LinuxEyeUsb, UsbDeadlineExpired, LegacyClockNotSubmitted,
    PartialWriteError, EyeUsbDisconnected, EyeUsbNodeMissing, EyeUsbNodePermissionDenied)


class Response(C.Structure):
    _fields_ = [('errno', C.c_int32), ('flags', C.c_uint32), ('value', C.c_uint64), ('written', C.c_size_t)]


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    lib.srl_usb_io_abi_version.argtypes = []
    lib.srl_usb_io_abi_version.restype = C.c_uint32
    if lib.srl_usb_io_abi_version() != 1:
        raise RuntimeError('Unsupported Rust USB I/O ABI')
    signatures = {
        'srl_usb_io_open': [C.c_uint32, C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t, C.POINTER(Response)],
        'srl_usb_io_call': [C.c_uint64, C.c_uint32, C.c_uint32, C.c_double,
                          C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t, C.POINTER(Response)],
        'srl_usb_io_close': [C.c_uint64],
    }
    for name, args in signatures.items():
        fn = getattr(lib, name); fn.argtypes = args; fn.restype = C.c_int32
    return lib


def library():
    return _library(str(default_library()))


def _status(status, response):
    if not status:
        return
    if status in (1, 10):
        raise ValueError('Invalid native USB argument, device identity or output capacity')
    if status in (5, 11):
        raise RuntimeError('USB transport is closed or the operation was already attempted')
    if status == 16:
        from .eye_capture import ProtocolError
        raise ProtocolError('Native USB device information failed profile validation')
    if status in (13, 14):
        error = UsbDeadlineExpired if status == 13 else LegacyClockNotSubmitted
        raise error('USB deadline expired before submitting the transfer')
    errors = {12: OSError, 15: PartialWriteError, 17: EyeUsbDisconnected,
              18: EyeUsbNodeMissing, 19: EyeUsbNodePermissionDenied}
    if status in errors:
        raise errors[status](response.errno, 'Native USB operation failed; OUT delivery may be uncertain')
    raise RuntimeError(f'Native USB I/O failure: {status}')


class RustLinuxEyeUsb(LinuxEyeUsb):
    def __init__(self, node, *, clock=time.monotonic, expected_topology=None,
                 response_profile='revision', backend=None, io_backend=None):
        if clock is not time.monotonic:
            raise ValueError('Rust USB requires time.monotonic deadlines; custom clocks are unsupported')
        if response_profile not in ('revision', 'platform-service'):
            raise ValueError('Unknown eye device-information response profile')
        if io_backend not in (None, 'rust'):
            raise ValueError('Native USB owner requires the rust I/O backend')
        from .wire_backend import wire_backend
        self.wire_backend = wire_backend(backend)
        self.io_backend = 'rust'; self.response_profile = response_profile; self.clock = clock
        self._lib = library(); self._lock = threading.RLock()
        node = str(node).encode('ascii')
        topology = b'' if expected_topology is None else expected_topology.encode('ascii')
        response = Response()
        _status(self._lib.srl_usb_io_open(1 if response_profile == 'revision' else 2,
            C.c_char_p(node), len(node), C.c_char_p(topology), len(topology), C.byref(response)), response)
        self._handle = response.value
        self._finalizer = weakref.finalize(self, self._lib.srl_usb_io_close, self._handle)

    def _call(self, operation, deadline=0.0, *, option=0, data=b'', capacity=0):
        if isinstance(deadline, bool) or not math.isfinite(deadline):
            raise ValueError('Expected a finite monotonic deadline')
        with self._lock:
            if not self._finalizer.alive:
                raise RuntimeError('USB transport is closed')
            output = C.create_string_buffer(capacity)
            response = Response()
            _status(self._lib.srl_usb_io_call(self._handle, operation, option, deadline,
                C.c_char_p(data), len(data), output, capacity, C.byref(response)), response)
            if response.written > capacity:
                raise RuntimeError('Invalid native USB output length')
            return response, output.raw[:response.written]

    @property
    def input_queue_status(self):
        with self._lock:
            if not self._finalizer.alive:
                return None
            response, raw = self._call(0, capacity=40)
        if not response.flags & 2:
            return None
        transfers, count, timeouts = struct.unpack_from('<QQQ', raw, 16)
        return dict(depth=4, transfer_bytes=16384, transfers_received=transfers,
                    bytes_received=count, poll_timeouts=timeouts)

    def _info(self, operation, deadline):
        from .eye_device_info import parse_device_info
        _, raw = self._call(operation, deadline, capacity=512)
        # Native already validated this profile. Convert the bounded response to
        # the existing dictionary API without allocating a second native owner.
        return parse_device_info(raw, response_profile=self.response_profile, backend='python')

    def read_device_info(self, deadline):
        return self._info(1, deadline)

    def query_device_info(self, deadline):
        return self._info(2, deadline)

    def read_tracker_clock_ctrl1(self, deadline):
        return self._call(3, deadline)[0].value

    def read_tracker_clock_legacy(self, deadline):
        return self._call(4, deadline)[0].value

    def read_tracker_clock_sample(self, method, deadline):
        if method not in ('ctrl1', 'legacy'):
            raise ValueError('Expected ctrl1 or legacy clock method')
        operation = 12 if method == 'ctrl1' else 13
        _, raw = self._call(operation, deadline, capacity=24)
        return struct.unpack('<3Q', raw)

    def probe_clock_method(self, deadline):
        method = self._call(5, deadline)[0].value
        if method not in (2, 3):
            raise RuntimeError('Invalid native clock method')
        return 'legacy' if method == 2 else 'ctrl1'

    def _channel_command(self, channel, deadline, *, opening):
        if type(channel) is not int or not 0 <= channel < 12:
            raise ValueError('Expected channel index 0..11')
        self._call(6 if opening else 7, deadline, option=channel)

    def next_unused_channel(self):
        return self._call(8)[0].value

    def read(self, deadline, *, max_bytes=None):
        if max_bytes is None:
            max_bytes = 16384 if self.response_profile == 'platform-service' else 65536
        if type(max_bytes) is not int or not 1 <= max_bytes <= 1024 * 1024:
            raise ValueError('Invalid bulk read bound')
        response, raw = self._call(9, deadline, option=max_bytes, capacity=max_bytes)
        return raw if response.flags & 1 else None

    def write(self, data, deadline):
        if not isinstance(data, bytes) or not 1 <= len(data) <= 1024 * 1024:
            raise ValueError('Supply bounded nonempty bulk bytes')
        return self._call(10, deadline, data=data)[0].value

    def close(self):
        with self._lock:
            self._finalizer()
