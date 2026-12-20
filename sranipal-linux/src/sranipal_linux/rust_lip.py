"""Optional Rust lip numerics, retaining the source-layout state interface.

Build rust/crates/sranipal-ffi first or set SRANIPAL_LINUX_RUST_LIBRARY to its
shared library. One processor owns one sequential stream; callers must not
modify its memory/output during a step. No compilation or device I/O occurs.
"""
import ctypes as C
from functools import lru_cache
from pathlib import Path
import threading

import numpy as np

from .lip_postprocess import LipPostprocessor
from .rust_library import default_library, load_library


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    lib.srl_lip_initialize.argtypes = [C.c_uint32, C.c_void_p, C.c_size_t]
    lib.srl_lip_initialize.restype = C.c_int32
    lib.srl_lip_step.argtypes = [C.c_uint32, C.c_void_p, C.c_size_t, C.c_void_p,
                                 C.c_size_t, C.c_void_p, C.c_size_t]
    lib.srl_lip_step.restype = C.c_int32
    return lib


class RustLipPostprocessor(LipPostprocessor):
    def __init__(self, version=2, *, library=None):
        if type(version) is not int or version not in (1, 2):
            raise ValueError('Expected lip numerical version 1 or 2')
        self.version = version
        self.library_path = Path(library).resolve() if library is not None else default_library()
        self._library = _library(str(self.library_path))
        self._lock = threading.Lock()
        self.memory = bytearray(0x310)
        self.values = np.frombuffer(self.memory, dtype='<f4')
        self.output = np.zeros(28 if version == 1 else 60, dtype=np.float32)
        buffer = (C.c_ubyte * len(self.memory)).from_buffer(self.memory)
        if self._library.srl_lip_initialize(version, buffer, len(self.memory)) != 0:
            raise RuntimeError('Rust lip state initialization failed')

    def step(self, raw):
        # Snapshot arbitrary input views, including ones into our own state.
        raw = np.array(raw, dtype=np.float32, copy=True, order='C')
        if raw.shape != (30,):
            raise ValueError('Expected 30 finite nonnegative model outputs')
        with self._lock:
            buffer = (C.c_ubyte * len(self.memory)).from_buffer(self.memory)
            status = self._library.srl_lip_step(self.version, buffer, len(self.memory),
                raw.ctypes.data, raw.size, self.output.ctypes.data, self.output.size)
            if status == 2:
                raise ValueError('Expected 30 finite nonnegative model outputs')
            if status != 0:
                raise RuntimeError(f'Rust lip processing failed with status {status}')
            return self.output[:27 if self.version == 1 else 60].copy()
