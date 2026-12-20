"""Independent opt-in for native facial image acquisition."""
import os
def v4l2_backend(backend=None):
    selected=os.environ.get('SRANIPAL_LINUX_V4L2','python') if backend is None else backend
    if selected not in ('python','rust'):raise ValueError('SRANIPAL_LINUX_V4L2 must be python or rust')
    if selected=='rust':
        from .rust_v4l2 import library
        library()
    return selected
