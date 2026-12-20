"""Continuous SDK eye predictions from already-associated images and measurements."""
import ctypes as C
from dataclasses import dataclass
from functools import lru_cache
import struct
from threading import Lock
import weakref

import numpy as np
from .model_assets import asset_root

from .eye_measurements import HtcCallbackSample, WearableVerboseSample
from .eye_pipeline import EyePredictionHistory
from .eye_tracker import EyeExpressionResult
from .frames import (EYE_IMAGE_END, EYE_LEGACY_VALUES_END, EYE_PREDICTION_END,
                     EYE_VERBOSE_END, EyeDataV2, Verbose)
from .lip_tracker import _int32
from .rust_library import default_library, load_library
from .rust_model import read_model_file


_FRAME_SIZE = C.sizeof(EyeDataV2)
_RAW_OFFSET = _FRAME_SIZE + EYE_PREDICTION_END
_MEMORY_OFFSET = _RAW_OFFSET + 5 * 4
_OUTPUT_SIZE = _MEMORY_OFFSET + 0x360


@lru_cache(maxsize=4)
def _library(path):
    build = 'cargo build --manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi'
    try:
        lib = load_library(path)
    except OSError as error:
        raise RuntimeError(f'Could not load Rust eye predictor library at {path}: {error}. '
                           f'Build it from the project directory with `{build}`.') from error

    def symbol(name):
        try:
            return getattr(lib, name)
        except AttributeError as error:
            raise RuntimeError(f'Rust eye predictor library at {path} is missing {name}. '
                               f'Rebuild it with `{build}`.') from error

    abi = symbol('srl_eye_predictor_abi_version')
    abi.argtypes = []
    abi.restype = C.c_uint32
    if abi() != 1:
        raise RuntimeError('Unsupported Rust eye predictor ABI')
    buf, size, handle = C.c_void_p, C.c_size_t, C.c_uint64
    signatures = {
        'srl_eye_predictor_create': [buf, size, buf, size, C.POINTER(handle)],
        'srl_eye_predictor_close': [handle],
        'srl_eye_predictor_process': [handle, buf, size, C.c_int32, C.c_int32, buf, size,
                                      C.c_uint32, buf, size],
        'srl_eye_predictor_infer': [handle, buf, size, C.POINTER(C.c_float), size],
        'srl_eye_predictor_stats': [handle, C.POINTER(C.c_uint64), size],
    }
    for name, arguments in signatures.items():
        fn = symbol(name)
        fn.argtypes = arguments
        fn.restype = C.c_int32
    return lib


def _check(status):
    if status == 0:
        return
    if status == 4:
        raise MemoryError('Rust eye predictor allocation failed')
    if status == 5:
        raise RuntimeError('Rust eye predictor is closed')
    errors = {1: 'Invalid Rust eye predictor arguments', 2: 'Invalid eye measurements or prediction',
              6: 'Eye predictor requires the supplied SRanipal 1.3.1.1 graph and weights',
              7: 'Unsupported eye model format'}
    if status in errors:
        raise ValueError(errors[status])
    raise RuntimeError(f'Rust eye predictor failed with status {status}')


def _pixels(image):
    if image is None:
        return None
    if isinstance(image, bytes):
        if len(image) != EYE_IMAGE_END - EYE_LEGACY_VALUES_END:
            raise ValueError('Expected 20000 stereo eye image bytes')
        return image
    image = np.asarray(image)
    if image.dtype != np.uint8 or image.shape != (100, 200):
        raise ValueError('Expected a 100x200 uint8 eye image')
    return image.tobytes()


@dataclass(frozen=True)
class EyePrediction:
    frame: EyeDataV2
    auxiliary: bytes
    result: EyeExpressionResult
    legacy: tuple[float, ...]
    memory: bytes
    raw: tuple[float, ...] | None


class RustEyePredictor:
    """One immutable model and two retained continuous predictor histories."""
    numeric_backend = 'rust'
    inference_backend = 'rust'

    def __init__(self, assets=None):
        root = asset_root(assets) / 'model/EyePrediction'
        self._lib = _library(str(default_library()))
        graph = read_model_file(root / '00-0000.params_opencl.json', 1024 * 1024)
        params = read_model_file(root / '00-0000.params_opencl.params', 512 * 1024 * 1024)
        handle = C.c_uint64()
        _check(self._lib.srl_eye_predictor_create(graph, len(graph), params, len(params), C.byref(handle)))
        self._handle = handle.value
        self._finalizer = weakref.finalize(self, self._lib.srl_eye_predictor_close, self._handle)
        self._lock = Lock()
        self._output = C.create_string_buffer(_OUTPUT_SIZE)
        self.prediction_history = EyePredictionHistory()

    def __enter__(self):
        if not self._finalizer.alive:
            raise RuntimeError('Rust eye predictor is closed')
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        with self._lock:
            self._finalizer()

    @property
    def inference_cache_info(self):
        stats = (C.c_uint64 * 2)()
        with self._lock:
            _check(self._lib.srl_eye_predictor_stats(self._handle, stats, len(stats)))
        return dict(actual_model_runs=stats[0], cache_hits=stats[1])

    def infer(self, image):
        """Get the shared CNN result without stepping either continuous predictor."""
        pixels = _pixels(image)
        output = (C.c_float * 5)()
        with self._lock:
            _check(self._lib.srl_eye_predictor_infer(self._handle, pixels, len(pixels) if pixels is not None else 0,
                                                     output, len(output)))
        return tuple(output)

    def predict(self, image, measurement, *, frame_sequence, timestamp_ms, legacy_bypass=False,
                v2_bypass=False, require_raw=False):
        if not isinstance(measurement, (HtcCallbackSample, WearableVerboseSample)):
            raise TypeError('Expected an HTC callback or wearable verbose sample')
        _int32(frame_sequence, 'frame_sequence')
        _int32(timestamp_ms, 'timestamp_ms')
        if any(type(flag) is not bool for flag in (legacy_bypass, v2_bypass, require_raw)):
            raise TypeError('Prediction modes must be Boolean')
        pixels = _pixels(image)
        measured = bytes(measurement.verbose_bytes)
        flags = int(legacy_bypass) | (int(v2_bypass) << 1) | (int(require_raw) << 2)
        with self._lock:
            _check(self._lib.srl_eye_predictor_process(self._handle, measured, len(measured),
                frame_sequence, timestamp_ms, pixels, len(pixels) if pixels is not None else 0,
                flags, self._output, _OUTPUT_SIZE))
            payload = self._output.raw
        frame = EyeDataV2.from_buffer_copy(payload)
        verbose = Verbose.from_buffer_copy(measured)
        raw = (None if legacy_bypass and v2_bypass and not require_raw
               else struct.unpack_from('<5f', payload, _RAW_OFFSET))
        processed = struct.unpack_from('<30f', payload, _FRAME_SIZE + EYE_IMAGE_END)
        result = EyeExpressionResult(frame_sequence, timestamp_ms, bool(verbose.left.validity & 1),
            bool(verbose.right.validity & 1), () if legacy_bypass and v2_bypass else raw, processed)
        legacy = struct.unpack_from('<6f', payload, _FRAME_SIZE + EYE_VERBOSE_END)
        return EyePrediction(frame, payload[_FRAME_SIZE:_RAW_OFFSET], result, legacy,
                             payload[_MEMORY_OFFSET:], raw)
