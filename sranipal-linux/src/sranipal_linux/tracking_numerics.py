"""Select measurement and clock conversions without opening any device."""
import os


def tracking_numeric_backend(backend=None):
    backend = os.environ.get('SRANIPAL_LINUX_TRACKING_NUMERICS', 'python') if backend is None else backend
    if backend not in ('python', 'rust'):
        raise ValueError('SRANIPAL_LINUX_TRACKING_NUMERICS must be python or rust')
    if backend == 'rust':
        from .rust_tracking import library
        library()
    return backend
