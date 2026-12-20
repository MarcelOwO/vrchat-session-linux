"""Native per-tracker advanced frequency file access."""
import ctypes as C
from functools import lru_cache
import os

from .rust_library import default_library, load_library


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    try:
        lib.srl_frequency_load.argtypes = [C.c_char_p, C.POINTER(C.c_uint32)]
        lib.srl_frequency_save.argtypes = [C.c_char_p, C.c_uint32]
    except AttributeError as error:
        raise RuntimeError('Rebuild sranipal-ffi to use native gaze-rate settings') from error
    lib.srl_frequency_load.restype = lib.srl_frequency_save.restype = C.c_int32
    return lib


def _check(code, path):
    if code == 0:
        return
    if code < 0:
        raise OSError(-code, os.strerror(-code), path)
    if code == 2:
        raise ValueError('Invalid saved advanced output frequency')
    if code == 3:
        raise ValueError('Saved frequency must be a regular file')
    raise RuntimeError(f'Native frequency file operation failed with status {code}')


def _path_bytes(path):
    raw = os.fsencode(path)
    if b'\x00' in raw:
        raise ValueError('embedded null byte')
    return raw


def load(path):
    hz = C.c_uint32()
    code = _library(str(default_library())).srl_frequency_load(_path_bytes(path), C.byref(hz))
    if code == 1:
        return None
    _check(code, path)
    return hz.value


def save(path, hz):
    _check(_library(str(default_library())).srl_frequency_save(_path_bytes(path), hz), path)
