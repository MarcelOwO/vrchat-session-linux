"""Pure native UVC codecs/replay and configuration of the owned capture ABI.

Import/load never opens a device. Live operations belong exclusively to the
V4L2 owner's locked transaction, using that owner's pinned shared library.
"""
import ctypes as C
from functools import lru_cache
import struct
from .rust_library import default_library
from .rust_usb_io import Response


def configure(lib):
    lib.srl_uvc_abi_version.argtypes = []
    lib.srl_uvc_abi_version.restype = C.c_uint32
    if lib.srl_uvc_abi_version() != 1:
        raise RuntimeError('Unsupported native UVC ABI')
    signatures = {
        'srl_uvc_transform': [C.c_uint32, C.c_uint32, C.c_void_p, C.c_size_t,
                              C.c_void_p, C.c_size_t, C.POINTER(Response)],
        'srl_uvc_replay': [C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t,
                           C.c_void_p, C.c_size_t, C.c_uint32, C.c_void_p,
                           C.c_size_t, C.POINTER(Response)],
        'srl_v4l2_start_facial': [C.c_uint64, C.c_uint32, C.POINTER(Response)],
    }
    for name, args in signatures.items():
        fn = getattr(lib, name)
        fn.argtypes = args
        fn.restype = C.c_int32
    return lib


@lru_cache(maxsize=4)
def _library(path):
    return configure(C.CDLL(path))


def library():
    return _library(str(default_library()))


def transform(action, option=0, data=b''):
    if type(action) is not int or action not in range(1, 7):
        raise ValueError('Unsupported UVC transform')
    if type(option) is not int or not 0 <= option <= 0xffffffff:
        raise ValueError('Invalid UVC option')
    if not isinstance(data, bytes) or len(data) > 1024 * 1024:
        raise ValueError('Expected bounded descriptor/report bytes')
    # Encoded descriptor records can be larger than their USB representation.
    capacity = 4 + 2 * len(data) if action <= 2 else 11 * 65536
    output = C.create_string_buffer(capacity)
    response = Response()
    status = library().srl_uvc_transform(action, option, C.c_char_p(data), len(data),
                                        output, capacity, C.byref(response))
    if status:
        raise ValueError(f'Native UVC transform failed: {status}')
    if response.written > capacity:
        raise RuntimeError('Invalid UVC output length')
    return output.raw[:response.written]


def replay(request, writes, reads, *, lower_retry=False):
    """Offline scripted HRESULT exchange, with complete input-buffer history."""
    if not isinstance(request, bytes) or not 2 <= len(request) <= 65536:
        raise ValueError('Expected a bounded immutable report')
    if type(lower_retry) is not bool:
        raise ValueError('Expected explicit retry selection')
    n = len(request)
    writes, reads = tuple(writes), tuple(reads)
    if max(len(writes), len(reads)) > 2048 or (len(writes) + len(reads)) * (n + 4) > 32 * 1024 * 1024:
        raise ValueError('Replay script too large')
    def script(steps):
        raw = bytearray()
        for status, data in steps:
            if type(status) is not int or not -(1 << 31) <= status < 1 << 31:
                raise ValueError('Expected a signed HRESULT')
            if not isinstance(data, bytes) or len(data) != n:
                raise ValueError('Expected full updated report bytes')
            raw += struct.pack('<i', status) + data
        return bytes(raw)
    w, r = script(writes), script(reads)
    capacity = 32 + n + len(w) + len(r)
    output = C.create_string_buffer(capacity)
    response = Response()
    status = library().srl_uvc_replay(C.c_char_p(request), n, C.c_char_p(w), len(writes),
                                     C.c_char_p(r), len(reads), 2 | int(lower_retry),
                                     output, capacity, C.byref(response))
    if status:
        raise ValueError(f'Native UVC replay failed: {status}')
    if not 32 + n <= response.written <= capacity or (response.written - 32 - n) % (n + 4):
        raise RuntimeError('Invalid UVC replay response length')
    raw = output.raw[:response.written]
    result = dict(zip(('status', 'write_status', 'write_calls', 'read_calls', 'last_marker',
                       'wait_count', 'physical_write_calls', 'physical_read_calls'),
                      struct.unpack_from('<ii6I', raw)))
    result['buffer'] = raw[32:32+n]
    trace = tuple((struct.unpack_from('<I', raw, i)[0] != 0, raw[i+4:i+4+n])
                  for i in range(32+n, len(raw), n+4))
    result['write_inputs'] = tuple(data for write, data in trace if write)
    result['read_inputs'] = tuple(data for write, data in trace if not write)
    return result
