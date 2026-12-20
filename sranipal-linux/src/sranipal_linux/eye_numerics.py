"""Explicit eye-expression backend selection for the incremental Rust port."""
import os


def eye_numeric_backend():
    backend = os.environ.get('SRANIPAL_LINUX_EYE_NUMERICS', 'python')
    if backend not in ('python', 'rust'):
        raise ValueError('SRANIPAL_LINUX_EYE_NUMERICS must be python or rust')
    if backend == 'rust':
        from .rust_eye import _library, default_library
        from .rust_eye_sdk import projection_library
        _library(str(default_library()))
        projection_library()
    return backend


def create_eye_postprocessor(version=2, *, backend=None):
    if type(version) is not int or version not in (1, 2):
        raise ValueError('Expected eye numerical version 1 or 2')
    backend = eye_numeric_backend() if backend is None else backend
    if backend == 'rust':
        from .rust_eye import RustEyePostprocessor
        return RustEyePostprocessor(version)
    if backend != 'python':
        raise ValueError('Unknown eye numerical backend')
    from .eye_postprocess import EyePostprocessor, EyePostprocessorV1
    return EyePostprocessorV1() if version == 1 else EyePostprocessor()


def process_legacy_memory(memory, raw, left_origin_valid, right_origin_valid, *, backend):
    if backend == 'rust':
        from .rust_eye import process_memory, _library, default_library
        return process_memory(memory, raw, version=1, left_origin_valid=left_origin_valid,
            right_origin_valid=right_origin_valid, library=_library(str(default_library())))
    if backend != 'python':
        raise ValueError('Unknown eye numerical backend')
    from .eye_postprocess import process_before_frown
    output, _ = process_before_frown(memory, raw, left_origin_valid, right_origin_valid)
    return output[:6]
