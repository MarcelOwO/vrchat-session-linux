"""ctypes adapter for projecting a synchronized v2 eye expression result."""
import ctypes as C
from functools import lru_cache

from .eye_tracker import EyeExpressionResult
from .frames import EyeDataV2, validate_frame
from .rust_library import default_library, load_library


@lru_cache(maxsize=4)
def _library(path):
    library = load_library(path)
    function = library.srl_eye_project_expressions
    function.argtypes = [C.c_void_p, C.c_size_t, C.c_int32, C.c_int32,
                         C.c_uint8, C.c_uint8, C.c_void_p, C.c_size_t,
                         C.c_void_p, C.c_size_t]
    function.restype = C.c_int32
    return library


def projection_library():
    return _library(str(default_library()))


def project_expressions(result, measured_frame):
    """Return an independent projected frame, retaining padding and untouched fields."""
    if not isinstance(result, EyeExpressionResult) or not isinstance(measured_frame, EyeDataV2):
        raise TypeError('Supply an expression result and measured EyeDataV2 frame')
    # ctypes releases the GIL during the call. Read only an owned snapshot.
    measured = EyeDataV2.from_buffer_copy(measured_frame)
    # The C ABI takes narrow integers. Compare in Python first so that e.g.
    # a timestamp 2**32 ahead cannot wrap to a false metadata match.
    sequence, timestamp = measured.frame_sequence, measured.timestamp
    if (sequence, timestamp) != (result.frame_sequence, result.timestamp_ms):
        raise ValueError('Expression and measured gaze frame metadata must match')
    left_valid = bool(measured.verbose.left.validity & 1)
    right_valid = bool(measured.verbose.right.validity & 1)
    if (left_valid, right_valid) != (result.left_origin_valid, result.right_origin_valid):
        raise ValueError('Origin validity must match the flags used by expression processing')
    values = tuple(result.processed)
    if len(values) != 30:
        raise ValueError('Supply 30 finite postprocessed expression values')
    processed = (C.c_float * 30)(*values)
    projected = EyeDataV2()
    status = projection_library().srl_eye_project_expressions(
        C.byref(measured), C.sizeof(measured), sequence, timestamp,
        left_valid, right_valid, processed, len(processed), C.byref(projected), C.sizeof(projected))
    if status == 2:
        # Preserve the public field-specific error on the exceptional path.
        validate_frame(measured)
        raise ValueError('Supply 30 finite postprocessed expression values')
    if status:
        raise RuntimeError(f'Rust eye SDK projection failed with status {status}')
    return projected
