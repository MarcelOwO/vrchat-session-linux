"""Private Rust conversion adapter; validation of public types stays in Python."""
import ctypes as C
from functools import lru_cache
import os
from pathlib import Path

from .rust_library import default_library, load_library

SIZES = {1: (72, 72), 2: (252, 248), 3: (248, 260), 4: (72, 48),
         5: (252, 200), 6: (252, 460), 7: (16, 24)}


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    lib.srl_tracking_convert.argtypes = [C.c_uint32, C.c_void_p, C.c_size_t,
                                        C.c_int64, C.c_void_p, C.c_size_t]
    lib.srl_tracking_convert.restype = C.c_int32
    for name, args, result in (
        ('srl_clock_adjust', [C.c_uint64, C.c_int64], C.c_uint64),
        ('srl_clock_timestamp_ms', [C.c_uint64], C.c_uint32),
        ('srl_clock_encode', [C.c_int64], C.c_uint64),
        ('srl_clock_decode', [C.c_uint32, C.c_uint32], C.c_uint64),
        ('srl_linux_sdk_clock', [C.c_uint64], C.c_uint64),
    ):
        function = getattr(lib, name)
        function.argtypes = args
        function.restype = result
    return lib


@lru_cache(maxsize=4)
def _configured_library(configured):
    path = Path(configured).expanduser().resolve() if configured else (
        Path(__file__).resolve().parents[2] / 'rust/target/release/libsranipal_ffi.so')
    return _library(str(path))


def library():
    return _configured_library(os.environ.get('SRANIPAL_LINUX_RUST_LIBRARY'))


def convert(kind, record, initial=None, *, offset=0):
    input_size, output_size = SIZES[kind]
    if len(record) != input_size or (initial is not None and len(initial) != output_size):
        raise ValueError('Invalid Rust tracking buffer length')
    if type(offset) is not int or not -(1 << 63) <= offset < (1 << 63):
        raise ValueError('Expected signed 64-bit clock offset')
    source = (C.c_ubyte*input_size).from_buffer_copy(record)
    output = (C.c_ubyte*output_size).from_buffer_copy(initial if initial is not None else bytes(output_size))
    status = library().srl_tracking_convert(kind, source, input_size, offset, output, output_size)
    if status == 2:
        raise ValueError('Invalid improvement count')
    if status != 0:
        raise RuntimeError(f'Rust tracking conversion failed with status {status}')
    return bytes(output)
