"""Rust-owned framing and request state; no device operations or implicit retries."""
import ctypes as C
from functools import lru_cache
import struct
import threading
import weakref
from .rust_library import default_library,load_library

MAX_INPUT=1024*1024
FRAME_OUTPUT=3*MAX_INPUT
BROKER_OUTPUT=28+4096*24


def _status(code):
    if code==0:return
    from .tobii_protocol import ServiceProtocolError
    if code==1:raise ValueError('Invalid Rust wire argument or output capacity')
    if code==2:raise ServiceProtocolError('Invalid service/USB size, payload prefix or channel')
    if code==4:raise MemoryError('Rust wire allocation failed')
    if code==5:raise RuntimeError('Rust wire handle is closed or has the wrong kind')
    if code==6:raise ServiceProtocolError('Truncated service stream')
    if code==7:raise ServiceProtocolError('Truncated USB envelope')
    if code==8:raise RuntimeError('Too many pending requests')
    if code==9:raise RuntimeError('Request identity/generation space exhausted; replace session')
    raise RuntimeError(f'Rust wire failure/poisoned state: {code}')


@lru_cache(maxsize=4)
def _library(path):
    lib=load_library(path)
    signatures={
        'srl_wire_create':[C.c_uint32,C.c_uint32,C.POINTER(C.c_uint64)],
        'srl_wire_close':[C.c_uint64],
        'srl_wire_framer':[C.c_uint64,C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)],
        'srl_wire_transform':[C.c_uint32,C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)],
        'srl_wire_broker':[C.c_uint64,C.c_uint32,C.c_uint32,C.c_uint32,C.c_double,C.c_double,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)],
    }
    for name,args in signatures.items():
        fn=getattr(lib,name);fn.argtypes=args;fn.restype=C.c_int32
    return lib


def library():return _library(str(default_library()))


def _packets(raw):
    from .tobii_protocol import ServiceMessage
    from .tobii_link import UsbServiceMessage
    count,=struct.unpack_from('<I',raw);position=4;packets=[]
    for _ in range(count):
        direction,kind,identity,channel,opcode,status,length=struct.unpack_from('<7I',raw,position);position+=28
        payload=raw[position:position+length];position+=length
        packets.append(UsbServiceMessage(direction,ServiceMessage(kind,identity,channel,opcode,status,payload)))
    if position!=len(raw):raise RuntimeError('Invalid native packet batch')
    return packets


class _State:
    def __init__(self,kind,option,capacity):
        self._lib=library();self._lock=threading.RLock();self._output=C.create_string_buffer(capacity)
        self._capacity=capacity;handle=C.c_uint64()
        _status(self._lib.srl_wire_create(kind,option,C.byref(handle)))
        self._handle=handle.value
        self._finalizer=weakref.finalize(self,self._lib.srl_wire_close,self._handle)
    @property
    def closed(self):return not self._finalizer.alive
    def close(self):
        with self._lock:self._finalizer()
    def _open(self):
        if self.closed:raise RuntimeError('Rust wire state is closed')


class RustFramer(_State):
    def __init__(self,kind,option=0):super().__init__(kind,option,FRAME_OUTPUT)
    def _action(self,action,data=b''):
        self._open();length=C.c_size_t()
        _status(self._lib.srl_wire_framer(self._handle,action,C.c_char_p(data),len(data),
            self._output,self._capacity,C.byref(length)))
        return C.string_at(self._output,length.value)
    def feed(self,data):
        if not isinstance(data,(bytes,bytearray,memoryview)):raise TypeError('Expected bytes')
        data=bytes(data)
        with self._lock:
            messages=[]
            try:
                if not data:return _packets(self._action(1))
                for start in range(0,len(data),MAX_INPUT):
                    messages.extend(_packets(self._action(1,data[start:start+MAX_INPUT])))
            except BaseException:
                # A later malformed chunk also discards partial input from the
                # public feed. Messages already built for this call are not exposed.
                if not self.closed:self._action(2)
                raise
            return messages
    def reset(self):
        with self._lock:self._action(2)
    def finish(self):
        with self._lock:self._action(3)
    @property
    def buffered_bytes(self):
        with self._lock:return struct.unpack('<Q',self._action(4))[0]


_local=threading.local()
def transform(operation,data,option=0):
    if len(data)>MAX_INPUT:
        from .tobii_protocol import ServiceProtocolError
        raise ServiceProtocolError('Service message exceeds budget')
    lib=library()
    if not hasattr(_local,'output'):_local.output=C.create_string_buffer(FRAME_OUTPUT)
    length=C.c_size_t()
    _status(lib.srl_wire_transform(operation,option,C.c_char_p(data),len(data),_local.output,FRAME_OUTPUT,C.byref(length)))
    return C.string_at(_local.output,length.value)


def decode(raw):return _packets(transform(1,raw))[0].message

def encode(words,payload):return transform(5,struct.pack('<6I',*words,len(payload))+payload)

def platform_writes(inner,channel):
    raw=transform(2,inner,channel);count,=struct.unpack_from('<I',raw);position=4;chunks=[]
    for _ in range(count):
        length,=struct.unpack_from('<I',raw,position);position+=4
        chunks.append(raw[position:position+length]);position+=length
    if position!=len(raw):raise RuntimeError('Invalid native write batch')
    return tuple(chunks)


class RustBrokerState(_State):
    def __init__(self,maximum):super().__init__(5,maximum,BROKER_OUTPUT)
    def action(self,action,identity=0,opcode=0,now=0.,timeout=1.):
        from .tobii_protocol import PendingRequest
        with self._lock:
            self._open();length=C.c_size_t()
            _status(self._lib.srl_wire_broker(self._handle,action,identity,opcode,now,timeout,
                self._output,self._capacity,C.byref(length)))
            raw=C.string_at(self._output,length.value)
            generation,next_id,pending,disposition,count=struct.unpack_from('<QQIII',raw)
            items=tuple(PendingRequest(*struct.unpack_from('<IIQd',raw,28+24*i)) for i in range(count))
            if len(raw)!=28+count*24:raise RuntimeError('Invalid native request batch')
            return (generation,next_id,pending,disposition),items
