"""Exclusive, process-scoped ownership for cooperating SDK frame writers."""
import fcntl
import os
from pathlib import Path
import stat
from .frames import EyeDataV2,LipWire,LipWireV1,frame_directory,_publish_frame

class FrameWriterBusy(RuntimeError):
    """Another cooperating process owns this output."""

class FrameLease:
    """Own selected output names until closed and invalidate them on shutdown.

    This is a cooperative host policy, not Windows runtime behavior. Lock files
    are deliberately retained: removing a lock inode would permit split locks.
    A crashed process releases flock automatically; old frames then expire via
    the native reader's existing freshness limit until the next owner starts.
    """
    def __init__(self,names,*,directory=None,wearable_only=False,preserve_existing=False):
        names=tuple(sorted(set(names)))
        if not names or any(name not in ('eye','lip','lip-v1') for name in names):raise ValueError('Invalid frame names')
        self.directory=Path(directory) if directory is not None else frame_directory()
        self.names=names;self._fds=[];self._owned={};self._closed=False
        self.wearable_only = wearable_only
        self.directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        info=self.directory.stat()
        if info.st_uid!=os.getuid() or info.st_mode&0o022:
            raise PermissionError('Frame directory must be owned by this user and not writable by others')
        try:
            for name in self.names:
                fd=os.open(self.directory/('.'+name+'.lock'),os.O_RDWR|os.O_CREAT|os.O_CLOEXEC|os.O_NOFOLLOW,0o600)
                self._fds.append(fd);info=os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o022 or info.st_nlink!=1:
                    raise PermissionError('Frame lock must be a private regular file')
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError as error:raise FrameWriterBusy(f'{name} output already has a writer') from error
            # Only after every lock is held, invalidate previous writers' data.
            # A trial using a separate output directory only reserves these locks.
            if not preserve_existing:
                for name in self.names:self._remove_previous(name)
        except BaseException:
            self._release_locks();self._closed=True;raise

    @property
    def closed(self):
        return self._closed

    def _remove_previous(self,name):
        path=self.directory/(name+'.frame')
        try:
            info=path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid():path.unlink()
        except FileNotFoundError:pass

    def __call__(self,frame,*,preview=None,eye_aux=None):
        if self._closed:raise RuntimeError('Frame writer is closed')
        name=('eye' if isinstance(frame,EyeDataV2) else 'lip' if isinstance(frame,LipWire)
              else 'lip-v1' if isinstance(frame,LipWireV1) else None)
        if name not in self.names:raise ValueError('Frame type is not owned by this writer')
        if self.wearable_only and name == 'eye':
            if eye_aux is not None:
                raise ValueError('Wearable-only acquisition supplies measurements without images')
            eye_aux = bytes(frame.verbose)
        identity=_publish_frame(frame,self.directory,preview=preview,eye_aux=eye_aux)
        self._owned[name]=identity

    def _release_locks(self):
        for fd in reversed(self._fds):os.close(fd)
        self._fds=[]

    def invalidate(self):
        """Remove this writer's frames while reserving the names for recovery."""
        first_error = None
        for name, identity in self._owned.copy().items():
            path = self.directory / (name + '.frame')
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity:
                    path.unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                if first_error is None:
                    first_error = error
                continue
            del self._owned[name]
        if first_error is not None:
            raise first_error

    def close(self):
        if self._closed:return
        self._closed=True
        try:self.invalidate()
        finally:
            self._owned.clear()
            self._release_locks()
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
