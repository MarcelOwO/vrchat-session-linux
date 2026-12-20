"""Native USB records and startup state; syscalls stay in the transport."""
import ctypes as C
from functools import lru_cache
import struct
import threading
import weakref
from .rust_library import default_library,load_library
from .usb_startup import UsbStartup

@lru_cache(maxsize=4)
def _library(path):
    lib=load_library(path)
    signatures={
        'srl_usb_transform':[C.c_uint32,C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)],
        'srl_usb_startup':[C.c_uint64,C.c_uint32,C.c_uint32,C.c_uint32,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)],
    }
    for name,args in signatures.items():fn=getattr(lib,name);fn.argtypes=args;fn.restype=C.c_int32
    return lib

def library():return _library(str(default_library()))
def _status(status,*,error=ValueError):
    if not status:return
    if status==16:raise RuntimeError('USB operation already attempted or channel state disallows this operation')
    if status==18:raise RuntimeError('All local USB channel slots are in use or uncertain')
    if status==5:raise RuntimeError('USB startup state is closed or has the wrong kind')
    if status==1 or 10<=status<=20:raise error(f'Invalid USB identity, record or configuration: {status}')
    raise RuntimeError(f'Native USB state failure: {status}')

def transform(action,option=0,data=b'',*,error=ValueError):
    output=C.create_string_buffer(4096);written=C.c_size_t()
    _status(library().srl_usb_transform(action,option,C.c_char_p(data),len(data),output,len(output),C.byref(written)),error=error)
    return C.string_at(output,written.value)

def device_info(data,profile,*,error):
    raw=transform(1,1 if profile=='revision' else 2,data,error=error)
    count,=struct.unpack_from('<I',raw);position=4;result={}
    for _ in range(count):
        pair=[]
        for _ in range(2):
            size,=struct.unpack_from('<I',raw,position);position+=4
            pair.append(raw[position:position+size].decode('ascii'));position+=size
        result[pair[0]]=pair[1]
    if position!=len(raw):raise RuntimeError('Invalid native USB metadata result')
    return result

class RustUsbStartup(UsbStartup):
    def __init__(self,*,backend=None):
        from .rust_wire import library as wire_library,_status as wire_status
        self.backend='rust';self._lib=library();self._lock=threading.RLock();self._output=C.create_string_buffer(20)
        self._wire=wire_library();handle=C.c_uint64();wire_status(self._wire.srl_wire_create(6,0,C.byref(handle)))
        self._handle=handle.value;self._finalizer=weakref.finalize(self,self._wire.srl_wire_close,self._handle)
    @property
    def closed(self):return not self._finalizer.alive
    def close(self):
        with self._lock:self._finalizer()
    def _step(self,action,channel=0,option=0):
        if any(type(v) is not int or not 0<=v<1<<32 for v in (action,channel,option)):raise ValueError('Expected uint32 startup arguments')
        with self._lock:
            if self.closed:raise RuntimeError('USB startup state is closed')
            written=C.c_size_t()
            _status(self._lib.srl_usb_startup(self._handle,action,channel,option,self._output,20,C.byref(written)))
            if written.value!=20:raise RuntimeError('Invalid native USB startup snapshot')
            return struct.unpack('<5I',self._output.raw)
