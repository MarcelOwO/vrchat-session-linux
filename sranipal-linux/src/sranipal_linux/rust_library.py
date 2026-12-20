"""Shared loader for the optional Rust numerical library; never builds code."""
import ctypes as C
from functools import cache, lru_cache
import os
from pathlib import Path


@cache
def _packaged_library():
    return Path(__file__).resolve().parents[2] / 'rust/target/release/libsranipal_ffi.so'


def default_library():
    configured = os.environ.get('SRANIPAL_LINUX_RUST_LIBRARY')
    if configured:
        return Path(configured).expanduser().resolve()
    return _packaged_library()


@lru_cache(maxsize=4)
def load_library(path):
    lib = C.CDLL(path)
    lib.srl_numeric_abi_version.argtypes = []
    lib.srl_numeric_abi_version.restype = C.c_uint32
    if lib.srl_numeric_abi_version() != 1:
        raise RuntimeError('Unsupported Rust numerical ABI')
    return lib
