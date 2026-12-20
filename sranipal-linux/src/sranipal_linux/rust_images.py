"""Rust owns sampled eye buffers, sequence gates, pairing and arrival expiry.

Python supplies its clock and presents existing immutable dataclasses. Snapshot
properties copy native state for diagnostics; no Python image cache is retained.
"""
import ctypes as C
from functools import lru_cache
import math
import struct
import threading
import time
import weakref
from .rust_library import default_library,load_library
from .limited_image_conversion import LimitedImageAssembler,LimitedImage,LimitedPair,_validate_image

OUTPUT=20080

@lru_cache(maxsize=4)
def _library(path):
    lib=load_library(path)
    signatures={
        'srl_images_create':[C.POINTER(C.c_uint64)],
        'srl_images_close':[C.c_uint64],
        'srl_images_step':[C.c_uint64,C.c_uint32,C.c_double,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)],
        'srl_images_sequence_gate':[C.c_uint32,C.c_uint32,C.c_uint32,C.POINTER(C.c_uint32)],
    }
    for name,args in signatures.items():
        fn=getattr(lib,name);fn.argtypes=args;fn.restype=C.c_int32
    return lib

def library():return _library(str(default_library()))

def _status(code):
    if code==0:return
    if code in (1,10,11,12,13):raise ValueError(f'Invalid Rust image argument, clock or capacity: {code}')
    if code==14:raise RuntimeError('Cannot change freshness with images pending')
    if code==4:raise MemoryError('Rust image allocation or handle exhaustion')
    if code==5:raise RuntimeError('Rust image assembler is closed')
    raise RuntimeError(f'Rust image assembler failure: {code}')

def sequence_gate(previous,first,second,sequence):
    for value in (previous,sequence):
        if type(value) is not int or not 0<=value<1<<32:raise ValueError('Expected uint32 sequence')
    output=(C.c_uint32*2)()
    _status(library().srl_images_sequence_gate(previous,int(bool(first))|int(bool(second))<<1,sequence,output))
    return bool(output[0]),output[1]

class RustLimitedImageAssembler(LimitedImageAssembler):
    def __init__(self,*,backend=None):
        self.backend='rust';self._lib=library();self._lock=threading.RLock()
        self._output=C.create_string_buffer(OUTPUT);self._maximum=None;self.arrival_clock=time.monotonic
        handle=C.c_uint64();_status(self._lib.srl_images_create(C.byref(handle)))
        self._handle=handle.value
        self._finalizer=weakref.finalize(self,self._lib.srl_images_close,self._handle)

    @property
    def closed(self):return not self._finalizer.alive

    def close(self):
        with self._lock:self._finalizer()

    def _action(self,action,now=0.,data=b''):
        if self.closed:raise RuntimeError('Rust image assembler is closed')
        written=C.c_size_t()
        _status(self._lib.srl_images_step(self._handle,action,now,C.c_char_p(data),len(data),
            self._output,OUTPUT,C.byref(written)))
        raw=C.string_at(self._output,written.value)
        previous,pending,expired,maximum,disposition,mask=struct.unpack_from('<IIQdII',raw)
        if len(raw)!=32+mask.bit_count()*10024 or mask>3 or pending>3 or disposition>2:
            raise RuntimeError('Invalid native image snapshot')
        images=[None,None];arrivals=[None,None];offset=32
        for eye in range(2):
            if mask & (1<<eye):
                identity,frame,timestamp,arrival=struct.unpack_from('<IIQd',raw,offset)
                if identity!=eye:raise RuntimeError('Invalid native image ordering')
                images[eye]=LimitedImage(identity,frame,timestamp,raw[offset+24:offset+10024])
                arrivals[eye]=arrival if maximum else None;offset+=10024
        return (previous,pending,expired,maximum or None,disposition),images,arrivals

    def _snapshot(self):
        with self._lock:return self._action(3)

    @property
    def previous_frame(self):return self._snapshot()[0][0]
    @property
    def expired_pending_images(self):return self._snapshot()[0][2]
    @property
    def max_pending_age(self):return self._snapshot()[0][3]
    @property
    def pending(self):return self._snapshot()[1]
    @property
    def pending_arrivals(self):return self._snapshot()[2]

    def configure_freshness(self,maximum,*,clock=time.monotonic):
        if isinstance(maximum,bool) or not isinstance(maximum,(int,float)) or not math.isfinite(maximum) or maximum<=0:
            raise ValueError('Maximum image age must be finite and positive')
        if not callable(clock):raise TypeError('Arrival clock must be callable')
        with self._lock:
            self._action(4,float(maximum));self._maximum=float(maximum);self.arrival_clock=clock

    def push(self,image):
        _validate_image(image)
        data=struct.pack('<IIQ',image.eye_id,image.source_frame,image.source_timestamp)+image.pixels
        with self._lock:
            now=0.
            if self._maximum is not None:
                now=self.arrival_clock()
                if isinstance(now,bool) or not isinstance(now,(int,float)) or not math.isfinite(now):
                    raise ValueError('Arrival clock returned an invalid time')
            info,images,arrivals=self._action(1,float(now),data)
            if info[4]!=2:return None
            return LimitedPair(*images,arrival_times=tuple(arrivals) if info[3] is not None else None)

    def reset(self):
        with self._lock:self._action(2)
