"""Native state and retry decisions for the eye service reconnect supervisor."""
import ctypes as C
from functools import lru_cache
import struct
import weakref

from .rust_library import default_library, load_library

_LENGTHS = struct.Struct('<4H')
_ABSENT = 0xffff
_MAX_STATE = 8 + _LENGTHS.size + 255 + 4096 + 255 + 255


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    u32, u64, secs = C.c_uint32, C.c_uint64, C.c_double
    for name, args in {
        'create': [u32, u64, secs, C.POINTER(u64)],
        'bind': [u64, C.c_void_p, C.c_size_t],
        'state': [u64, C.c_void_p, C.c_size_t],
        'retry': [u64, u32, secs, C.POINTER(secs)],
        'start': [u32, u32, u32, secs],
        'close': [u64],
    }.items():
        fn = getattr(lib, 'srl_eye_reconnect_' + name)
        fn.argtypes = args
        fn.restype = C.c_int32
    return lib


def library():
    return _library(str(default_library()))


def _check(code):
    if code == 0:
        return
    if code == 1:
        raise ValueError('Invalid eye reconnect identity or retry policy')
    if code == 2:
        raise RuntimeError('Cannot replace the reconnect identity')
    if code == 4:
        raise OverflowError('Eye reconnect supervisor resources exhausted')
    if code == 5:
        raise RuntimeError('Eye reconnect supervisor is closed')
    raise RuntimeError(f'Native eye reconnect failure {code}')


def _flag(value):
    if type(value) is not bool:
        raise ValueError('Expected a boolean reconnect flag')
    return value


def _remaining(value):
    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise ValueError('Expected remaining reconnect time in seconds')
    return (value is not None, 0. if value is None else value)


class RustEyeReconnect:
    backend = 'rust'

    def __init__(self, learn, limit, interval):
        if type(limit) is not int or limit < 0:
            raise ValueError('Expected a nonnegative reconnect attempt limit')
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise ValueError('Expected a positive reconnect interval')
        self._lib = library()
        handle = C.c_uint64()
        _check(self._lib.srl_eye_reconnect_create(_flag(learn), min(limit, (1 << 64) - 1),
                                                 interval, C.byref(handle)))
        self._handle = handle.value
        self._finalizer = weakref.finalize(self, self._lib.srl_eye_reconnect_close, self._handle)

    def close(self):
        self._finalizer()

    def bind(self, sysfs_name, unit_serial, hid_port, hid_serial):
        if not isinstance(unit_serial, str):
            raise ValueError('Cannot bind reconnects without a usable unit serial')
        if not isinstance(sysfs_name, str) or (hid_port is not None and not isinstance(hid_port, str)):
            raise ValueError('Expected a sysfs port name')
        if hid_serial is not None and not isinstance(hid_serial, bytes):
            raise ValueError('Expected HID serial bytes')
        fields = (sysfs_name.encode(), unit_serial.encode('ascii'),
                  hid_port.encode() if hid_port is not None else None, hid_serial)
        if any(len(field) > limit for field, limit in zip(fields, (255, 4096, 255, 255))
               if field is not None):
            raise ValueError('Eye reconnect identity exceeds native bounds')
        header = _LENGTHS.pack(*(len(f) if f is not None else _ABSENT for f in fields))
        raw = header + b''.join(f for f in fields if f is not None)
        _check(self._lib.srl_eye_reconnect_bind(self._handle, C.c_char_p(raw), len(raw)))

    def snapshot(self):
        """Return attempts and the optional streaming identity from one native read."""
        raw = C.create_string_buffer(_MAX_STATE)
        size = self._lib.srl_eye_reconnect_state(self._handle, raw, len(raw))
        if size < 0:
            _check(-size)
        if not 8 <= size <= len(raw):
            raise RuntimeError('Invalid eye reconnect snapshot length')
        data = raw[:size]
        attempts, = struct.unpack_from('<Q', data)
        if size == 8:
            return attempts, None
        lengths = _LENGTHS.unpack_from(data, 8)
        pos = 8 + _LENGTHS.size
        fields = []
        for n in lengths:
            if n == _ABSENT:
                fields.append(None)
            else:
                fields.append(data[pos:pos+n])
                pos += n
        if pos != size:
            raise RuntimeError('Invalid eye reconnect identity lengths')
        usb, serial, hid, hid_serial = fields
        return attempts, (usb.decode(), serial.decode('ascii'), hid.decode() if hid is not None else None, hid_serial)

    def start(self, stopped, require_fresh, remaining):
        if not self._finalizer.alive:
            raise RuntimeError('Eye reconnect supervisor is closed')
        result = self._lib.srl_eye_reconnect_start(_flag(stopped), _flag(require_fresh), *_remaining(remaining))
        if result == 3:
            raise TimeoutError('Reconnect duration expired before recovery')
        if not 0 <= result <= 2:
            raise ValueError('Invalid eye reconnect start decision')
        return (None, 0, 2)[result]

    def retry(self, remaining):
        delay = C.c_double()
        _check(self._lib.srl_eye_reconnect_retry(self._handle, *_remaining(remaining), C.byref(delay)))
        return delay.value or None
