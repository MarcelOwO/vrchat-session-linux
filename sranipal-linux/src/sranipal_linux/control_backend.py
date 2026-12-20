"""Freeze control codec selection inside synchronous session-owned builders."""
from contextlib import contextmanager
from contextvars import ContextVar
from .wire_backend import wire_backend

_selected=ContextVar('sranipal_control_backend',default=None)

def control_backend(backend=None):
    return wire_backend(_selected.get() if backend is None else backend)

@contextmanager
def use_control_backend(backend):
    token=_selected.set(control_backend(backend))
    try:yield
    finally:_selected.reset(token)
