"""Native worker scheduling with no Python callbacks on the worker thread."""
import ctypes as C
import math
import struct
import time
import weakref
from .hid_control import HidDisconnected
from .hid_keepalive import HidKeepaliveWorker, HidKeepaliveDisconnected, KeepaliveState
from .rust_hid_io import RustLinuxHid, library as hid_library, _status as hid_status
from .rust_usb_io import Response

SNAPSHOT_BYTES = 2112
STATES = (KeepaliveState.NEW, KeepaliveState.RUNNING, KeepaliveState.FAILED, KeepaliveState.STOPPED)
_retired_libraries = set()

def _retire(lib, handle):
    # An abandoned worker can still be inside kernel I/O. Keep its code loaded
    # for process lifetime even after its Python owner/finalizer is collected.
    _retired_libraries.add(lib)
    return lib.srl_hid_worker_close(handle)

def _configure(lib):
    version = lib.srl_hid_worker_abi_version
    version.argtypes = []; version.restype = C.c_uint32
    if version() != 1:
        raise RuntimeError('Unsupported native HID worker ABI')
    signatures = {
        'srl_hid_worker_create': [C.c_uint64, C.c_void_p, C.c_size_t, C.c_uint32, C.c_uint32, C.POINTER(Response)],
        'srl_hid_worker_call': [C.c_uint64, C.c_uint32, C.c_double, C.c_void_p, C.c_size_t, C.POINTER(Response)],
        'srl_hid_worker_close': [C.c_uint64],
    }
    for name, args in signatures.items():
        function = getattr(lib, name); function.argtypes = args; function.restype = C.c_int32
    return lib

def library():
    return _configure(hid_library())

def _error(kind, number):
    if kind == 17:
        return HidDisconnected(number, 'HTC HID disconnected during acquisition or input')
    if kind == 12:
        return OSError(number, 'HID operation failed; a feature write may have uncertain delivery')
    if kind == 19:
        return PermissionError('Observation mode cannot send feature reports')
    if kind == 10:
        return ValueError('Invalid native HID worker value')
    return RuntimeError(f'Native HID worker failure: {kind}')

def _status(status, response, action):
    if not status:
        return
    if status == 20:
        message = 'HID worker did not stop; its handle is still in use' if action == 4 else 'Keepalive worker did not start'
        raise TimeoutError(message)
    if status == 11:
        raise RuntimeError('Keepalive worker already started or is not running')
    if action in (2, 3) and status >= 10:
        cause = _error(status, response.errno)
        if isinstance(cause, HidDisconnected):
            raise HidKeepaliveDisconnected('HID disconnected') from cause
        raise RuntimeError('HID keepalive failed') from cause
    if status == 21:
        raise _error(status, response.errno)
    hid_status(status, response)

class RustHidKeepaliveWorker(HidKeepaliveWorker):
    def __init__(self, transport, serial, *, request_status=False, clock=time.monotonic,
                 own_transport=False, backend=None):
        if backend not in (None, 'rust'):
            raise ValueError('Native keepalive requires rust backend')
        if type(request_status) is not bool or type(own_transport) is not bool:
            raise ValueError('Expected explicit request-status and ownership booleans')
        if not isinstance(transport, RustLinuxHid):
            raise TypeError('Native keepalive requires a RustLinuxHid transport')
        if clock is not time.monotonic:
            raise ValueError('Native keepalive requires the system monotonic clock')
        if not isinstance(serial, bytes) or not 1 <= len(serial) <= 1024 or b'\0' in serial:
            raise ValueError('Expected 1..1024 immutable non-NUL serial bytes')
        self.backend = 'rust'; self.transport = transport; self.request_status = request_status
        self.clock = clock; self._serial = serial
        # Configure the library that owns this HID ID, even if environment
        # selection has since changed. No device I/O occurs during creation.
        self._lib = _configure(transport._lib)
        with transport._lock:
            if not transport._finalizer.alive:
                raise RuntimeError('HID transport is closed')
            response = Response()
            _status(self._lib.srl_hid_worker_create(transport._handle, C.c_char_p(serial), len(serial),
                    int(request_status), int(own_transport), C.byref(response)), response, -1)
            self._handle = response.value
            self._finalizer = weakref.finalize(self, _retire, self._lib, self._handle)
            if own_transport:
                transport._finalizer.detach()

    def _call(self, action, timeout=0.0):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 <= timeout <= 86400:
            raise ValueError('Expected finite timeout seconds in 0..86400')
        capacity = SNAPSHOT_BYTES if action == 0 else 0
        output = C.create_string_buffer(capacity); response = Response()
        # No Python lock across wait/stop: another caller must be able to stop
        # a worker whose initial feature ioctl is blocked. The C registry pins it.
        _status(self._lib.srl_hid_worker_call(self._handle, action, timeout, output, capacity,
                                            C.byref(response)), response, action)
        if response.written != capacity:
            raise RuntimeError('Invalid native HID worker response length')
        return output.raw

    def _snapshot(self):
        values = struct.unpack('<8I260Q', self._call(0))
        if values[0] >= len(STATES):
            raise RuntimeError('Invalid native HID worker state')
        return values

    @property
    def state(self): return STATES[self._snapshot()[0]]
    @property
    def last_error(self):
        snapshot = self._snapshot()
        return _error(snapshot[6], snapshot[7]) if snapshot[6] else None
    @property
    def valid_reports(self): return self._snapshot()[8]
    @property
    def ignored_reports(self): return self._snapshot()[9]
    @property
    def status_requests_sent(self): return self._snapshot()[10]
    @property
    def keepalives_sent(self): return self._snapshot()[11]

    def status_snapshot(self):
        snapshot = self._snapshot()
        return {'valid_status_reports': snapshot[8], 'ignored_reports': snapshot[9],
                'status_requests_sent': snapshot[10], 'keepalive_responses_sent': snapshot[11],
                'status_codes': {str(code): value for code, value in enumerate(snapshot[12:]) if value}}

    def start(self):
        self._call(1)
        return self

    def wait_ready(self, timeout): self._call(2, timeout)
    def check(self): self._call(3)
    def stop(self, timeout=1.0): self._call(4, timeout)
