"""Serial-scoped Linux storage of the tracker's advanced gaze frequency (Hz)."""
import os
import stat
import struct
import tempfile

from .local_calibration_profile import tracker_state_path
from .control_backend import control_backend


def frequency_hz(value):
    if type(value) is not int or not 0 <= value <= 0xffffffff:
        raise ValueError('Advanced output frequency must be an unsigned whole number of Hz')
    return value


def load_frequency(serial, *, backend=None):
    path = tracker_state_path(serial, 'frequency', '.bin')
    if control_backend(backend) == 'rust':
        from .rust_frequency import load
        return load(path)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError('Saved frequency must be a regular file')
        data = stream.read(5)
    if len(data) != 4:
        raise ValueError('Invalid saved advanced output frequency')
    return struct.unpack('<I', data)[0]


def save_frequency(serial, hz, *, backend=None):
    hz = frequency_hz(hz)
    path = tracker_state_path(serial, 'frequency', '.bin')
    if control_backend(backend) == 'rust':
        from .rust_frequency import save
        save(path, hz)
        return
    data = struct.pack('<I', hz)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
