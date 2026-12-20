"""Bounded Rust CPU kernels behind the existing graph evaluator.

No model or tensor pointer is retained by native code. NumPy owns boundary
arrays; convolution, pooling, dense, ReLU and preprocessing run in Rust.
"""
import ctypes as C
from functools import lru_cache
import os
from pathlib import Path
import numpy as np

from .rust_library import default_library,load_library

MAX_ELEMENTS=32*1024*1024


def _error(message):
    from .legacy_tvm import FormatError
    return FormatError(message)


def _status(value):
    if value==1:raise _error('Invalid Rust tensor shape, length or workspace bound')
    if value==2:raise _error('Nonfinite Rust tensor input or result')
    if value==4:raise MemoryError('Rust inference workspace allocation failed')
    if value!=0:raise RuntimeError(f'Rust inference failed with status {value}')


def _array(value,ndim):
    value=np.asarray(value)
    if value.dtype!=np.float32 or value.ndim!=ndim or not value.size or value.size>MAX_ELEMENTS:
        raise _error('Expected a bounded float32 tensor with the required rank')
    # np.ascontiguousarray alone can preserve unaligned float storage.
    return np.require(value,dtype=np.float32,requirements=['C','A'])


class RustInferenceOperators:
    def __init__(self,path):
        self.library_path=path
        self.library=load_library(path)
        self._operator=self.library.srl_inference_operator
        self._operator.argtypes=[C.c_uint32,C.c_void_p,C.c_size_t,C.c_uint32,
                                C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,
                                C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t]
        self._operator.restype=C.c_int32
        self._preprocess=self.library.srl_inference_preprocess
        self._preprocess.argtypes=[C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t]
        self._preprocess.restype=C.c_int32

    def _run(self,kind,dims,x,weight,bias,shape,*,relu=False):
        if any(type(n) is not int or not 0<n<2**32 for n in dims):
            raise _error('Invalid Rust tensor dimensions')
        size=1
        for n in shape:
            size*=n
            if n<1 or size>MAX_ELEMENTS:raise _error('Rust tensor output exceeds workspace bound')
        dimensions=(C.c_uint32*len(dims))(*dims)
        output=np.empty(shape,dtype=np.float32)
        _status(self._operator(kind,dimensions,len(dims),int(relu),x.ctypes.data,x.size,
            weight.ctypes.data if weight is not None else None,weight.size if weight is not None else 0,
            bias.ctypes.data if bias is not None else None,bias.size if bias is not None else 0,
            output.ctypes.data,output.size))
        return output

    def convolution(self,x,weight,bias,*,relu=False):
        x,weight,bias=_array(x,4),_array(weight,4),_array(bias,1)
        n,c,h,w=x.shape;o,wc,kh,kw=weight.shape
        if c!=wc or kh>h or kw>w or bias.shape!=(o,):raise _error('Invalid convolution dimensions')
        return self._run(1,(n,c,h,w,o,kh,kw),x,weight,bias,(n,o,h-kh+1,w-kw+1),relu=relu)

    def pooling(self,x):
        x=_array(x,4);n,c,h,w=x.shape
        if h%2 or w%2:raise _error('Pool requires even spatial dimensions')
        return self._run(2,(n,c,h,w),x,None,None,(n,c,h//2,w//2))

    def dense(self,x,weight,bias,*,relu=False):
        x,weight,bias=_array(x,2),_array(weight,2),_array(bias,1)
        rows,features=x.shape;outputs,wf=weight.shape
        if features!=wf or bias.shape!=(outputs,):raise _error('Invalid dense dimensions')
        return self._run(3,(rows,features,outputs),x,weight,bias,(rows,outputs),relu=relu)

    def preprocess(self,image,layout):
        if layout not in ('eye','lip'):raise _error('layout must be eye or lip')
        size=100 if layout=='eye' else 400
        if image.dtype!=np.uint8 or image.shape!=(size,2*size):
            raise _error(f'{layout} image must be uint8 grayscale {size*2}x{size}')
        image=np.ascontiguousarray(image)
        output=np.empty((1,2,100,100),dtype=np.float32)
        _status(self._preprocess(1 if layout=='eye' else 2,image.ctypes.data,image.size,
                                output.ctypes.data,output.size))
        return output


@lru_cache(maxsize=4)
def _configured_operators(configured):
    path=Path(configured).expanduser().resolve() if configured else (
        Path(__file__).resolve().parents[2]/'rust/target/release/libsranipal_ffi.so')
    return RustInferenceOperators(str(path))


def operators():
    return _configured_operators(os.environ.get('SRANIPAL_LINUX_RUST_LIBRARY'))
