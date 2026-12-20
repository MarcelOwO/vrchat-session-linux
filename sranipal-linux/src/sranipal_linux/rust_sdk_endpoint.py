"""Run Python SDK request handlers on connections admitted by a native listener."""
import ctypes as C
import logging
import os
import socket
import threading

from .rust_master_transport import _check


def configure_listener(lib):
    lib.srl_master_listener_abi_version.argtypes = []
    lib.srl_master_listener_abi_version.restype = C.c_uint32
    if lib.srl_master_listener_abi_version() != 1:
        raise RuntimeError('Unsupported Rust SDK listener ABI')
    for name, arguments in {
        'bind': [C.c_uint16, C.c_int32, C.POINTER(C.c_uint64), C.POINTER(C.c_uint16)],
        'accept': [C.c_uint64, C.POINTER(C.c_uint64), C.POINTER(C.c_int32)],
        'release': [C.c_uint64, C.c_uint64],
        'stop': [C.c_uint64],
        'close': [C.c_uint64],
    }.items():
        function = getattr(lib, 'srl_master_listener_' + name)
        function.argtypes = arguments
        function.restype = C.c_int32


class NativeSdkEndpoint:
    def __init__(self, lib, port, handler, backlog):
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError('SDK port is out of range')
        self._lib = lib
        self._handler = handler
        self._workers = set()
        self._lock = threading.Lock()
        self._handle = C.c_uint64()
        bound = C.c_uint16()
        _check(lib.srl_master_listener_bind(port, backlog, C.byref(self._handle), C.byref(bound)))
        self.server_address = ('127.0.0.1', bound.value)

    def __enter__(self):
        return self

    def stop(self):
        _check(self._lib.srl_master_listener_stop(self._handle))

    def _release(self, token):
        _check(self._lib.srl_master_listener_release(self._handle, token))

    def _serve_peer(self, peer, token):
        try:
            with peer:
                try:
                    try:
                        address = peer.getpeername()
                    except OSError:
                        return  # The connection closed while its worker was starting.
                    self._handler(peer, address, self)
                finally:
                    try:
                        peer.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
        finally:
            try:
                self._release(token)
            finally:
                with self._lock:
                    self._workers.discard(threading.current_thread())

    def _start_worker(self, fd, token):
        peer = None
        worker = None
        try:
            peer = socket.socket(socket.AF_INET, socket.SOCK_STREAM, fileno=fd)
            worker = threading.Thread(target=self._serve_peer, args=(peer, token))
            with self._lock:
                self._workers.add(worker)
            worker.start()
        except BaseException:
            if peer is None:
                os.close(fd)
            else:
                peer.close()
            with self._lock:
                self._workers.discard(worker)
            self._release(token)
            raise

    def run(self):
        while True:
            token, fd = C.c_uint64(), C.c_int32()
            code = self._lib.srl_master_listener_accept(self._handle, C.byref(token), C.byref(fd))
            if code == 2:
                return
            _check(code)
            try:
                self._start_worker(fd.value, token.value)
            except Exception:
                logging.getLogger(__name__).exception('Could not start an SDK connection handler')

    def __exit__(self, *_):
        # RuntimeHost joins the accept loop before exiting this context. A
        # partially bound host can also exit here without having started it.
        try:
            self.stop()
            with self._lock:
                workers = tuple(self._workers)
            for worker in workers:
                worker.join()
        finally:
            _check(self._lib.srl_master_listener_close(self._handle))
