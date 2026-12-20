"""Same-user local control channel for the experimental eye sensitivity API."""
import fcntl
import os
from pathlib import Path
import socket
import stat
import struct
import threading
from .frames import frame_directory

_REQUEST=struct.Struct('<8sId')
_RESPONSE=struct.Struct('<id')
_MAGIC=b'SRPARAM1'

class EyeParameterServer:
    """Serve GET/SET requests against a live runtime, with bounded I/O.

    The caller owns the server lifecycle and must supply a runtime configured
    with a gaze smoother. The socket is local, same-UID only and created in a
    user-owned directory that is not writable by others.
    """
    def __init__(self,runtime,*,directory=None):
        self.runtime=runtime;self.directory=Path(directory) if directory is not None else frame_directory()
        self.path=self.directory/'eye-parameters.sock';self.socket=None;self.thread=None
        self._stop=threading.Event();self._identity=None
        self._owner_fd = None

    def _acquire_endpoint(self):
        """Reclaim a recorded socket only after the previous owner has exited."""
        lock_path = self.directory / ('.' + self.path.name + '.lock')
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    info.st_mode & 0o022 or info.st_nlink != 1):
                raise PermissionError('Invalid control socket lock file')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                entry = self.path.lstat()
            except FileNotFoundError:
                pass
            else:
                if (stat.S_ISSOCK(entry.st_mode) and entry.st_uid == os.getuid() and
                        os.read(fd, 128) == self._socket_record(entry)):
                    self.path.unlink()
            self._owner_fd = fd
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _socket_record(info):
        return f'{info.st_dev} {info.st_ino} {info.st_ctime_ns}\n'.encode('ascii')

    def _release_endpoint(self):
        if self._owner_fd is not None:
            os.close(self._owner_fd)
            self._owner_fd = None

    def start(self):
        if self.socket is not None or self.thread is not None:raise RuntimeError('Parameter server already started')
        self.runtime.get_gaze_sensitivity()  # Validate before creating a socket.
        self.directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        info=self.directory.stat()
        if info.st_uid!=os.getuid() or info.st_mode&0o022:
            raise PermissionError('Parameter directory must be private to the current user')
        self._acquire_endpoint()
        sock=None
        bound=False
        try:
            sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            sock.bind(str(self.path));bound=True
            info=os.lstat(self.path);self._identity=(info.st_dev,info.st_ino);os.chmod(self.path,0o600)
            record = self._socket_record(self.path.lstat())
            if os.pwrite(self._owner_fd, record, 0) != len(record):
                raise OSError('Incomplete control socket ownership record')
            os.ftruncate(self._owner_fd, len(record))
            sock.listen(8);sock.settimeout(.1);self.socket=sock
            self.thread=threading.Thread(target=self._serve,args=(sock,),name='sranipal-eye-parameters',daemon=True)
            self.thread.start()
        except BaseException:
            if sock is not None:sock.close()
            try:
                if bound:self._unlink_owned()
            finally:
                self._release_endpoint()
            self.socket=None;self.thread=None
            raise
        return self

    def _unlink_owned(self):
        try:
            info=os.lstat(self.path)
            if self._identity==(info.st_dev,info.st_ino) and stat.S_ISSOCK(info.st_mode):os.unlink(self.path)
        except FileNotFoundError:pass

    def _serve(self,listener):
        while not self._stop.is_set():
            try:client,_=listener.accept()
            except socket.timeout:continue
            except OSError:break
            with client:
                try:self._handle(client)
                except (OSError,ValueError,RuntimeError):pass

    def _handle(self,client):
        client.settimeout(.5)
        _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=os.getuid():return
        body=bytearray()
        while len(body)<_REQUEST.size:
            part=client.recv(_REQUEST.size-len(body))
            if not part:return
            body.extend(part)
        magic,operation,value=_REQUEST.unpack(body)
        status=0;result=0.
        try:
            if magic!=_MAGIC or operation not in (1,2,3):status=1
            elif operation==2:
                self.runtime.set_gaze_sensitivity(value)
            if status==0:
                result=(float(self.runtime.is_user_calibration_needed()) if operation==3
                        else self.runtime.get_gaze_sensitivity())
        except ValueError:status=1
        except RuntimeError:status=13
        client.sendall(_RESPONSE.pack(status,result))

    def close(self):
        self._stop.set();sock=self.socket;self.socket=None
        if sock is not None:sock.close()
        if self.thread is not None:self.thread.join(timeout=1.0);self.thread=None
        if self._owner_fd is not None:
            try:self._unlink_owned()
            finally:self._release_endpoint()
    def __enter__(self):return self.start()
    def __exit__(self,*_):self.close()
