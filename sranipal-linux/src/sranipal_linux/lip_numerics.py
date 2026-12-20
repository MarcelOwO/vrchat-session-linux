"""Explicit backend selection for the incremental Rust migration."""
import os


def lip_numeric_backend():
    backend = os.environ.get('SRANIPAL_LINUX_LIP_NUMERICS', 'python')
    if backend not in ('python', 'rust'):
        raise ValueError('SRANIPAL_LINUX_LIP_NUMERICS must be python or rust')
    if backend == 'rust':
        # Fail before a host creates registry entries or a producer opens a
        # camera. Explicit selection never silently falls back to Python.
        from .rust_lip import _library, default_library
        _library(str(default_library()))
    return backend


def create_lip_postprocessor(version, *, backend=None):
    if type(version) is not int or version not in (1, 2):
        raise ValueError('Expected lip numerical version 1 or 2')
    backend = lip_numeric_backend() if backend is None else backend
    if backend == 'rust':
        from .rust_lip import RustLipPostprocessor
        return RustLipPostprocessor(version)
    if backend != 'python':
        raise ValueError('Unknown lip numerical backend')
    if version == 1:
        from .lip_postprocess_v1 import LipPostprocessorV1
        return LipPostprocessorV1()
    from .lip_postprocess import LipPostprocessor
    return LipPostprocessor()
