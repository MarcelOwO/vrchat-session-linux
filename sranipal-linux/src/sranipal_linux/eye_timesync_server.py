"""Local bounded request channel for a service-thread clock sample."""
import os
import socket
import struct
import threading
from .eye_parameter_server import EyeParameterServer,_REQUEST,_RESPONSE,_MAGIC

class _Ready:
    def get_gaze_sensitivity(self):return 0.

class TimeSyncRequests:
    """One outstanding clock sample shared by local and hosted SDK clients."""
    def __init__(self):
        self._closed = False
        self.requested=threading.Event()
        self._lock=threading.Lock();self._done=threading.Event()
        self._generation=0;self._waiting=None;self._pending=None;self._status=13

    def take(self):
        with self._lock:
            token=self._pending;self._pending=None;self.requested.clear()
            return token

    def complete(self,token,accepted,*,exhausted=False):
        with self._lock:
            if not self._closed and token==self._waiting:
                self._status = 0 if accepted else -1 if exhausted else 13
                self._done.set()

    def is_waiting(self,token):
        with self._lock:
            return self._waiting==token and not self._done.is_set()

    def request(self):
        return self.request_status() == 0

    def request_status(self):
        """Return 0 on a completed exchange, -1 on exhaustion, or 13 if unavailable."""
        with self._lock:
            if self._closed or self._waiting is not None:
                return 13
            self._generation+=1;token=self._generation
            self._waiting=token;self._pending=token;self._status=13
            self._done.clear();self.requested.set()
        completed=self._done.wait(.4)
        with self._lock:
            status = self._status if completed and self._waiting == token else 13
            if self._waiting==token:self._waiting=None
            if self._pending==token:self._pending=None;self.requested.clear()
        return status

    def close(self):
        with self._lock:
            self._closed = True
            self._status = 13
            self._pending = None
            self.requested.clear()
            self._done.set()


class EyeTimeSyncServer(EyeParameterServer):
    def __init__(self, requests, *, directory=None):
        super().__init__(_Ready(), directory=directory)
        self.path = self.directory/'eye-timesync.sock'
        self.requests = requests
        self.requested = requests.requested

    def _handle(self,client):
        client.settimeout(.5)
        _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=os.getuid():return
        data=bytearray()
        while len(data)<_REQUEST.size:
            part=client.recv(_REQUEST.size-len(data))
            if not part:return
            data.extend(part)
        magic,operation,value=_REQUEST.unpack(data)
        if magic!=_MAGIC or operation!=4 or value!=0.:
            client.sendall(_RESPONSE.pack(1,0.));return
        client.sendall(_RESPONSE.pack(self.requests.request_status(),0.))
