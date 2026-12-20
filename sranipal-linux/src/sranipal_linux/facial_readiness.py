"""Version-specific readiness between opening the facial camera and its first frame."""
import fcntl
import os
from pathlib import Path
import stat
import tempfile


MAGIC = b'SRLIPC01'
RECORD_NAMES = {1: 'lip-v1.ready', 2: 'lip.ready', 'both': 'lip-both.ready'}
_MODULE_VERSIONS = {9: ('both', 1, 2), 10: ('both', 1), 15: ('both', 2)}


def announce_facial_camera(directory, version):
    """Announce an opened camera in its SDK lease directory until the returned file closes."""
    path = Path(directory) / RECORD_NAMES[version]
    record = tempfile.NamedTemporaryFile(dir=directory, prefix='.facial-ready-', delete=False)
    try:
        fcntl.flock(record, fcntl.LOCK_EX)
        record.write(MAGIC)
        record.flush()
        os.replace(record.name, path)
        return record
    except BaseException:
        try:
            record.close()
        finally:
            Path(record.name).unlink(missing_ok=True)
        raise


def _live_record(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
                or info.st_nlink != 1 or info.st_size != len(MAGIC)):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return os.read(fd, len(MAGIC)) == MAGIC
        return False
    except OSError:
        return False
    finally:
        os.close(fd)


def announced_facial_camera(directory, kind):
    """Return whether an opened producer is awaiting a first frame for this module."""
    return any(_live_record(Path(directory) / RECORD_NAMES[version])
               for version in _MODULE_VERSIONS.get(kind, ()))
