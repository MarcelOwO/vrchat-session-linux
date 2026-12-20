"""HID I/O is an independent opt-in; codec selection uses the wire backend."""
import os
def hid_backend(backend=None):
    selected=os.environ.get('SRANIPAL_LINUX_HID','python') if backend is None else backend
    if selected not in ('python','rust'):raise ValueError('SRANIPAL_LINUX_HID must be python or rust')
    if selected=='rust':
        from .rust_hid_io import library
        library()
    return selected
