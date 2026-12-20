"""Optional Rust eye expressions with the original mutable state layout.

One processor owns one sequential history. Callers may checkpoint its memory
between steps, but must not mutate it during a call. No device or model I/O.
"""
import ctypes as C
from functools import lru_cache
from pathlib import Path
import threading

import numpy as np

from .eye_postprocess import EyePostprocessor
from .rust_library import default_library, load_library


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    lib.srl_eye_initialize.argtypes = [C.c_void_p, C.c_size_t]
    lib.srl_eye_initialize.restype = C.c_int32
    lib.srl_eye_step.argtypes = [C.c_uint32, C.c_void_p, C.c_size_t,
        C.c_void_p, C.c_size_t, C.c_uint8, C.c_uint8, C.c_void_p, C.c_size_t]
    lib.srl_eye_step.restype = C.c_int32
    return lib


def process_memory(memory, raw, *, version, left_origin_valid, right_origin_valid, library):
    """Process an existing state, including a separately retained legacy branch."""
    if type(version) is not int or version not in (1, 2):
        raise ValueError('Expected eye numerical version 1 or 2')
    if type(left_origin_valid) is not bool or type(right_origin_valid) is not bool:
        raise ValueError('Supply explicit per-eye origin-validity booleans')
    if not isinstance(memory, bytearray) or len(memory) != 0x360:
        raise ValueError('Eye state must contain 0x360 mutable bytes')
    # Take a copy before Rust can mutate a possibly aliased source buffer.
    raw = np.array(raw, dtype=np.float32, copy=True, order='C')
    if raw.shape != (5,):
        raise ValueError('Supply five finite nonnegative eye-network outputs')
    output = np.zeros(6 if version == 1 else 30, dtype=np.float32)
    buffer = (C.c_ubyte * len(memory)).from_buffer(memory)
    status = library.srl_eye_step(version, buffer, len(memory), raw.ctypes.data,
        raw.size, left_origin_valid, right_origin_valid, output.ctypes.data, output.size)
    if status == 2:
        raise ValueError('Supply five finite nonnegative eye-network outputs')
    if status != 0:
        raise RuntimeError(f'Rust eye processing failed with status {status}')
    return output


class RustEyePostprocessor(EyePostprocessor):
    def __init__(self, version=2, *, library=None):
        if type(version) is not int or version not in (1, 2):
            raise ValueError('Expected eye numerical version 1 or 2')
        self.version = version
        self.library_path = Path(library).resolve() if library is not None else default_library()
        self._library = _library(str(self.library_path))
        self._lock = threading.Lock()
        self.memory = bytearray(0x360)
        buffer = (C.c_ubyte * len(self.memory)).from_buffer(self.memory)
        if self._library.srl_eye_initialize(buffer, len(self.memory)) != 0:
            raise RuntimeError('Rust eye initialization failed')

    def step(self, raw, *, left_origin_valid, right_origin_valid):
        with self._lock:
            return process_memory(self.memory, raw, version=self.version,
                left_origin_valid=left_origin_valid, right_origin_valid=right_origin_valid,
                library=self._library)
