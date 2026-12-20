"""Explicit transport framing, request state, event payload and control codec selection."""
import os


def wire_backend(backend=None):
    value=os.environ.get('SRANIPAL_LINUX_WIRE','python') if backend is None else backend
    if value not in ('python','rust'):raise ValueError('SRANIPAL_LINUX_WIRE must be python or rust')
    if value=='rust':
        from .rust_wire import library
        library()
        from .rust_payload import library as payload_library
        payload_library()
        from .rust_control import library as control_library
        control_library()
        from .rust_images import library as images_library
        images_library()
        from .rust_time_sync import library as timesync_library
        timesync_library()
        from .rust_usb import library as usb_library
        usb_library()
        from .rust_hid import library as hid_library
        hid_library()
    return value
