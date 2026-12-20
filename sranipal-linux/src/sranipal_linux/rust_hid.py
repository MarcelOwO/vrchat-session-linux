"""Offline HTC report and HID descriptor codecs. Import/preflight performs no I/O."""
import ctypes as C
from functools import lru_cache
import struct
from .rust_library import default_library,load_library
from .rust_usb_io import Response

@lru_cache(maxsize=4)
def _library(path):
    lib=load_library(path)
    lib.srl_hid_abi_version.argtypes=[];lib.srl_hid_abi_version.restype=C.c_uint32
    if lib.srl_hid_abi_version()!=1:raise RuntimeError('Unsupported Rust HID ABI')
    lib.srl_hid_transform.argtypes=[C.c_uint32,C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(Response)]
    lib.srl_hid_transform.restype=C.c_int32
    return lib
def library():return _library(str(default_library()))
def transform(action,data=b'',option=0):
    if not isinstance(data,bytes):raise TypeError('HID codec input must be bytes')
    if len(data)>4096:
        if action in (6,7):
            from .hid_descriptor import HidDescriptorError
            raise HidDescriptorError('HID descriptor exceeds 4096 bytes')
        raise ValueError('HID input exceeds 4096 bytes')
    if type(option) is not int or not 0<=option<1<<32:raise ValueError('Invalid HID codec option')
    output=C.create_string_buffer(32772);response=Response()
    status=library().srl_hid_transform(action,option,C.c_char_p(data),len(data),output,len(output),C.byref(response))
    if status:
        if action in (6,7) and status in (1,10,13):
            from .hid_descriptor import HidDescriptorError
            raise HidDescriptorError(f'Invalid or unsupported HID descriptor: {status}')
        if status in (1,10,11,12,13):raise ValueError(f'Invalid HID report or serial: {status}')
        raise RuntimeError(f'Native HID codec failed: {status}')
    if response.written>len(output):raise RuntimeError('Invalid native HID result length')
    return response.value,output.raw[:response.written]
def usages(data):
    _,raw=transform(6,data);count,=struct.unpack_from('<I',raw)
    if len(raw)!=4+8*count:raise RuntimeError('Invalid native HID usages')
    return tuple(struct.unpack_from('<II',raw,4+8*i) for i in range(count))
