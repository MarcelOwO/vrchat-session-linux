"""Rust-owned immutable model, graph execution and packed-image preprocessing.

Python only reads file bytes and marshals boundary arrays. Rust independently
verifies identities and parses the archive. Use the native sranipal-model CLI
for evaluation without Python file I/O or NumPy. Explicitly close long-lived
models when no longer needed; a finalizer is also provided.
"""
import ctypes as C
from functools import lru_cache
from pathlib import Path
from threading import RLock
import weakref
import numpy as np
from .rust_library import default_library,load_library


def _error(message):
    from .legacy_tvm import FormatError
    return FormatError(message)


def _status(value):
    if value==0:return
    if value==4:raise MemoryError('Rust model allocation failed')
    if value in (1,2,6,7):
        raise _error({1:'Invalid Rust model input shape or length',2:'Nonfinite Rust model input or result',
                      6:'Rust model requires the supplied SRanipal 1.3.1.1 graph and weights',
                      7:'Unsupported Rust model graph or parameter archive'}[value])
    if value==5:raise RuntimeError('Rust model handle is closed or unknown')
    raise RuntimeError(f'Rust model failed with status {value}')


@lru_cache(maxsize=4)
def model_library(path):
    lib=load_library(path)
    signatures={
        'srl_model_create':[C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_uint64)],
        'srl_model_close':[C.c_uint64],
        'srl_model_info':[C.c_uint64,C.c_void_p,C.c_size_t],
        'srl_model_run':[C.c_uint64,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t],
        'srl_model_image':[C.c_uint64,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t],
    }
    for name,args in signatures.items():
        fn=getattr(lib,name);fn.argtypes=args;fn.restype=C.c_int32
    return lib


def read_model_file(path,limit):
    with Path(path).open('rb') as stream:data=stream.read(limit+1)
    if len(data)>limit:raise _error('Model file exceeds size limit')
    return data


class RustModel:
    """A narrow image/tensor API; legacy mutable parameter maps are not exposed."""
    __slots__=('_kind','_library','_handle','_finalizer','_lock','__weakref__')
    inference_backend='rust-model'
    input_shape=(1,2,100,100)

    def __init__(self,kind,graph,params):
        if kind not in ('eye','lip'):raise _error('Model kind must be eye or lip')
        self._kind=kind
        self._library=model_library(str(default_library()))
        self._lock=RLock()
        graph=read_model_file(graph,1024*1024);params=read_model_file(params,512*1024*1024)
        handle=C.c_uint64()
        _status(self._library.srl_model_create(1 if kind=='eye' else 2,
            C.c_char_p(graph),len(graph),C.c_char_p(params),len(params),C.byref(handle)))
        self._handle=handle.value
        self._finalizer=weakref.finalize(self,self._library.srl_model_close,self._handle)

    @property
    def closed(self):return not self._finalizer.alive

    @property
    def cache_token(self):
        return None if self.closed else (self._handle,id(self._library),self._kind)

    def close(self):
        with self._lock:self._finalizer()

    def __enter__(self):
        self._ensure_open();return self

    def __exit__(self,*exc):self.close()

    def _ensure_open(self):
        if self.closed:raise RuntimeError('Rust model is closed')

    def describe(self):
        with self._lock:
            self._ensure_open()
            output=(C.c_uint64*8)()
            _status(self._library.srl_model_info(self._handle,output,8))
            fields=('kind_id','input_elements','output_elements','parameter_tensors',
                    'parameter_count','working_float_elements','image_scratch_bytes','successful_runs')
            return dict(zip(fields,output),inference_backend=self.inference_backend,input_shape=list(self.input_shape))

    def _call(self,fn,input):
        with self._lock:
            self._ensure_open()
            output=np.empty((1,5 if self._kind=='eye' else 30),dtype=np.float32)
            _status(fn(self._handle,input.ctypes.data,input.size,output.ctypes.data,output.size))
            return [output]

    def run(self,tensor,trace=False):
        if trace:raise _error('Native model tracing is not supported; use LegacyModel for layer inspection')
        tensor=np.asarray(tensor)
        if tensor.dtype!=np.float32 or tensor.shape!=self.input_shape:
            raise _error(f'input must be finite float32 {self.input_shape}')
        return self._call(self._library.srl_model_run,np.require(tensor,requirements=['C','A']))

    def run_image(self,image):
        image=np.asarray(image);size=100 if self._kind=='eye' else 400
        if image.dtype!=np.uint8 or image.shape!=(size,2*size):
            raise _error(f'{self._kind} image must be uint8 grayscale {2*size}x{size}')
        return self._call(self._library.srl_model_image,np.require(image,requirements=['C','A']))
