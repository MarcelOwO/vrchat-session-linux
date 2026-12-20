"""Coordinate the standalone dashboard and first-use prompt across Linux processes."""
import fcntl
import os
from pathlib import Path
import stat


def _lock_fd(stack, name):
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or '/tmp')
    path = runtime / f'sranipal-{name}-{os.getuid()}.lock'
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise OSError(f'Invalid {name} lock file')
    return fd


def _try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def claim_agreement(stack):
    return _try_lock(_lock_fd(stack, 'eye-agreement'))


def wait_for_panel(stack):
    # The dashboard releases the foreground after hiding all of its layers.
    # Kernel locks are also released if the process exits unexpectedly.
    fcntl.flock(_lock_fd(stack, 'openxr-agreement-pending'), fcntl.LOCK_EX)
    fcntl.flock(_lock_fd(stack, 'openxr-panel'), fcntl.LOCK_EX)


class StandaloneSession:
    def __init__(self, stack):
        self.instance = _lock_fd(stack, 'openxr-dashboard')
        self.owner = _try_lock(self.instance)
        if not self.owner:
            # Multiple launch requests can coalesce into one focus request.
            os.pwrite(self.instance, b'1', 0)
            return
        os.ftruncate(self.instance, 0)
        self.agreement = _lock_fd(stack, 'openxr-agreement-pending')
        self.panel = _lock_fd(stack, 'openxr-panel')
        self.has_panel = False

    def focus_requested(self):
        if not os.pread(self.instance, 1, 0):
            return False
        os.ftruncate(self.instance, 0)
        return True

    def offer_panel(self):
        if not _try_lock(self.agreement):
            return False
        try:
            if not self.has_panel:
                self.has_panel = _try_lock(self.panel)
            return self.has_panel
        finally:
            fcntl.flock(self.agreement, fcntl.LOCK_UN)

    def release_panel(self):
        if self.has_panel:
            fcntl.flock(self.panel, fcntl.LOCK_UN)
            self.has_panel = False
