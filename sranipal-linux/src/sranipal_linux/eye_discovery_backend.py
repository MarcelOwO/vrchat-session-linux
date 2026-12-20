"""Select eye discovery once for a service and its reconnect attempts."""
from contextvars import ContextVar
from functools import wraps
import os

_service_backend = ContextVar('eye_discovery_backend', default=None)


def eye_discovery_backend():
    selected = _service_backend.get()
    if selected is not None:
        return selected
    selected = os.environ.get('SRANIPAL_LINUX_EYE_DISCOVERY', 'python')
    if selected == 'rust':
        from .rust_eye_discovery import library
        library()
    elif selected != 'python':
        raise ValueError('SRANIPAL_LINUX_EYE_DISCOVERY must be python or rust')
    return selected


def pin_eye_discovery(run):
    @wraps(run)
    def wrapped(*args, **kwargs):
        token = _service_backend.set(eye_discovery_backend())
        try:
            return run(*args, **kwargs)
        finally:
            _service_backend.reset(token)
    return wrapped
