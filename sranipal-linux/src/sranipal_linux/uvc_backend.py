"""Independent, explicit selection of native facial sensor controls."""
import os

def uvc_backend(backend=None):
    selected = os.environ.get('SRANIPAL_LINUX_UVC', 'python') if backend is None else backend
    if selected not in ('python', 'rust'):
        raise ValueError('SRANIPAL_LINUX_UVC must be python or rust')
    if selected == 'rust':
        from .rust_uvc import library
        library()  # Load and check symbols before discovery or device operations.
    return selected
