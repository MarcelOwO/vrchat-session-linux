"""Actual USB I/O selection, independent of codecs and numerical backends."""
import os


def usb_backend(backend=None):
    value = os.environ.get('SRANIPAL_LINUX_USB', 'python') if backend is None else backend
    if value not in ('python', 'rust'):
        raise ValueError('SRANIPAL_LINUX_USB must be python or rust')
    if value == 'rust':
        from .rust_usb_io import library
        library()  # Check all native I/O symbols before HID/device startup.
    return value
