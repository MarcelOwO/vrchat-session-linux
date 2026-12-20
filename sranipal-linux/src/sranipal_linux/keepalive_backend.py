"""Keepalive scheduling is a separate opt-in from codecs and HID syscalls."""
import os

def keepalive_backend(backend=None, *, preflight=True):
    selected = os.environ.get('SRANIPAL_LINUX_KEEPALIVE', 'python') if backend is None else backend
    if selected not in ('python', 'rust'):
        raise ValueError('SRANIPAL_LINUX_KEEPALIVE must be python or rust')
    if selected == 'rust' and preflight:
        from .rust_hid_keepalive import library
        library()
    return selected
