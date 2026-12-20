"""Independent opt-in for native facial inventory, selection and probing."""
import os

def facial_discovery_backend(backend=None):
    selected = os.environ.get('SRANIPAL_LINUX_FACIAL_DISCOVERY', 'python') if backend is None else backend
    if selected not in ('python', 'rust'):
        raise ValueError('SRANIPAL_LINUX_FACIAL_DISCOVERY must be python or rust')
    if selected == 'rust':
        from .rust_facial_discovery import library
        library()  # No device I/O; fail before enumeration/probing.
    return selected
