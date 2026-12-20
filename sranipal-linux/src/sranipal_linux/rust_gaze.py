"""Optional Rust gaze bank with the existing Python history/checkpoint interface.

The current runtime keeps its Python scalar state objects for compatibility.
One C call processes all eighteen vectors, including the SDK field mapping.
No model, clock or device is accessed. Callers own stream synchronization.
"""
import ctypes as C
from functools import lru_cache
import math
from pathlib import Path
import struct

from .frames import Verbose
from .gaze_filter import GazeOneEuro, GazeSmoother, _check_factor
from .rust_library import default_library, load_library

FILTER_COUNT = 18
STATE_BYTES = 1592
_FILTER = struct.Struct('<7d?7x2d?7x')
# Python exposes output-vector order; the original bank stores combined
# direction before combined origin (EyeCameraModule dispatcher RVA0x39d0).
_BANK_ORDER = (3, 4, 5, 0, 1, 2, *range(6, 18))


def encode_state(smoother):
    """Include every defined scalar field; Python has no padding-byte state."""
    if len(smoother.filters) != FILTER_COUNT:
        raise ValueError('Expected eighteen gaze filters')
    memory = bytearray(STATE_BYTES)
    memory[0] = int(bool(smoother.enabled))
    for index, logical_index in enumerate(_BANK_ORDER):
        f = smoother.filters[logical_index]
        _FILTER.pack_into(memory, 8 + index*_FILTER.size, f.frequency, f.min_cutoff,
            f.beta, f.derivative_cutoff, f.last_time, f.signal.value, f.signal.raw,
            f.signal.initialized, f.derivative.value, f.derivative.raw, f.derivative.initialized)
    return memory


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    for name in ('srl_gaze_initialize', 'srl_gaze_set_sensitivity'):
        method = getattr(lib, name)
        method.argtypes = [C.c_void_p, C.c_size_t, C.c_double]
        method.restype = C.c_int32
    lib.srl_gaze_apply.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t,
                                  C.c_double, C.c_void_p, C.c_size_t]
    lib.srl_gaze_apply.restype = C.c_int32
    return lib


def _check_status(status):
    if status == 2:
        raise ValueError('Invalid gaze sensitivity, measurement or timestamp')
    if status != 0:
        raise RuntimeError(f'Rust gaze processing failed with status {status}')


class RustGazeSmoother(GazeSmoother):
    numeric_backend = 'rust'

    def __init__(self, setting=None, *, library=None):
        self.library_path = Path(library).resolve() if library is not None else default_library()
        self._library = _library(str(self.library_path))
        super().__init__(setting)
        memory = bytearray(STATE_BYTES)
        buffer = (C.c_ubyte*STATE_BYTES).from_buffer(memory)
        _check_status(self._library.srl_gaze_initialize(buffer, STATE_BYTES, self._setting.value))
        self._restore(memory)

    def _restore(self, memory):
        self.enabled = bool(memory[0])
        for index, logical_index in enumerate(_BANK_ORDER):
            f = self.filters[logical_index]
            (f.frequency, f.min_cutoff, f.beta, f.derivative_cutoff, f.last_time,
             f.signal.value, f.signal.raw, f.signal.initialized, f.derivative.value,
             f.derivative.raw, f.derivative.initialized) = _FILTER.unpack_from(memory, 8 + index*_FILTER.size)

    def set_sensitivity(self, value):
        _check_factor(value)
        memory = encode_state(self)
        buffer = (C.c_ubyte*STATE_BYTES).from_buffer(memory)
        _check_status(self._library.srl_gaze_set_sensitivity(buffer, STATE_BYTES, float(value)))
        if value < 1:
            # Match the original interface's reset ownership: old checkpoints
            # stay independent, and a same-value setter still resets history.
            self.filters = [GazeOneEuro(sensitivity=value) for _ in range(FILTER_COUNT)]
        self._restore(memory)
        self._setting.value = float(value)

    def apply(self, verbose, timestamp):
        if not isinstance(verbose, Verbose):
            raise TypeError('Expected Verbose gaze data')
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp) or timestamp < 0:
            raise ValueError('Expected nonnegative finite timestamp')
        memory = encode_state(self)
        buffer = (C.c_ubyte*STATE_BYTES).from_buffer(memory)
        source = (C.c_ubyte*C.sizeof(Verbose)).from_buffer_copy(bytes(verbose))
        output = Verbose()
        _check_status(self._library.srl_gaze_apply(buffer, STATE_BYTES, source, C.sizeof(source),
                                                  float(timestamp), C.byref(output), C.sizeof(output)))
        self._restore(memory)
        return output
