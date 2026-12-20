"""Native HTC hidraw owner; compatible with the existing keepalive worker."""
import ctypes as C
from functools import lru_cache
import math
import os
from pathlib import Path
import threading
import weakref
from .hid_control import LinuxHid,HidDisconnected
from .rust_hid import _library as codec_library
from .rust_library import default_library
from .rust_usb_io import Response

@lru_cache(maxsize=4)
def _library(path):
    lib=codec_library(path)
    signatures={
        'srl_hid_open':[C.c_void_p,C.c_size_t,C.c_uint32,C.POINTER(Response)],
        'srl_hid_close':[C.c_uint64,C.POINTER(Response)],
        'srl_hid_call':[C.c_uint64,C.c_uint32,C.c_double,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(Response)],
    }
    for name,args in signatures.items():fn=getattr(lib,name);fn.argtypes=args;fn.restype=C.c_int32
    return lib
def library():return _library(str(default_library()))
def _status(status,response):
    if not status:return
    if status in (1,10):raise ValueError('Invalid HID argument, descriptor, serial or device identity')
    if status in (5,11):raise RuntimeError('HID transport is closed')
    if status==19:raise PermissionError('Observation mode cannot send feature reports')
    if status==17:raise HidDisconnected(response.errno,'HTC HID disconnected during acquisition or input')
    if status==12:raise OSError(response.errno,'HID operation failed; a feature write may have uncertain delivery')
    raise RuntimeError(f'Native HID operation failed: {status}')
def _close(lib,handle):
    response=Response();return lib.srl_hid_close(handle,C.byref(response)),response

class RustLinuxHid(LinuxHid):
    def __init__(self,node,*,writable=False,io_backend=None):
        if type(writable) is not bool:raise ValueError('Expected explicit HID writable boolean')
        if io_backend not in (None,'rust'):raise ValueError('Native HID requires rust I/O backend')
        self.io_backend='rust';self.writable=writable;self._lib=library();self._lock=threading.RLock()
        raw=os.fsencode(str(node));response=Response()
        _status(self._lib.srl_hid_open(C.c_char_p(raw),len(raw),int(writable),C.byref(response)),response)
        self._handle=response.value;self._finalizer=weakref.finalize(self,_close,self._lib,self._handle)
    def _call(self,operation,deadline=0.0,*,data=b'',capacity=0):
        if isinstance(deadline,bool) or not math.isfinite(deadline):raise ValueError('Expected finite monotonic deadline')
        with self._lock:
            if not self._finalizer.alive:raise RuntimeError('HID transport is closed')
            output=C.create_string_buffer(capacity);response=Response()
            _status(self._lib.srl_hid_call(self._handle,operation,deadline,C.c_char_p(data),len(data),output,capacity,C.byref(response)),response)
            if response.written>capacity:raise RuntimeError('Invalid native HID result length')
            return response,output.raw[:response.written]
    def _report_descriptor(self):return self._call(1,capacity=4096)[1]
    def require_status_usage(self):self._call(2)
    def require_tracking_status_report(self):self._call(3)
    def serial_bytes(self):return self._call(4,capacity=255)[1]
    def require_usb_port(self,expected,*,sysfs=Path('/sys')):
        raw=expected.encode('ascii')+b'\0'+os.fsencode(sysfs)
        self._call(5,data=raw)
    def read(self,deadline):
        result,raw=self._call(6,deadline,capacity=4096);return raw if result.flags&1 else None
    def read_eye_info(self):
        return self._call(8, capacity=64)[1]
    def send_feature(self,report):
        if not isinstance(report,bytes):raise ValueError('Expected immutable HTC feature report bytes')
        self._call(7,data=report)
    def close(self):
        with self._lock:
            if self._finalizer.alive:
                status,response=self._finalizer();_status(status,response)
