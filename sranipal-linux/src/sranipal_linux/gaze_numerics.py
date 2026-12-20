"""Explicit gaze backend selection, independent of eye expression selection."""
import os


def gaze_numeric_backend():
    backend = os.environ.get('SRANIPAL_LINUX_GAZE_NUMERICS', 'python')
    if backend not in ('python', 'rust'):
        raise ValueError('SRANIPAL_LINUX_GAZE_NUMERICS must be python or rust')
    if backend == 'rust':
        from .rust_gaze import _library, default_library
        _library(str(default_library()))
    return backend


def create_gaze_smoother(setting=None, *, backend=None):
    backend = gaze_numeric_backend() if backend is None else backend
    if backend == 'rust':
        from .rust_gaze import RustGazeSmoother
        return RustGazeSmoother(setting)
    if backend != 'python':
        raise ValueError('Unknown gaze numerical backend')
    from .gaze_filter import GazeSmoother
    return GazeSmoother(setting)
