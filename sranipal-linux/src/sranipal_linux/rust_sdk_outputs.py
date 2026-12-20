"""ViveSR master-port polling requests and replies backed by Rust."""
import ctypes as C
from functools import lru_cache
from operator import index
import os

from .rust_library import default_library, load_library


class _Request(C.Structure):
    _fields_ = [('sequence', C.c_uint16), ('module_id', C.c_uint16),
                ('command', C.c_uint16), ('count', C.c_uint16), ('fields', C.c_uint16 * 64)]


class _Field(C.Structure):
    _fields_ = [('data', C.c_char_p), ('length', C.c_uint64)]


@lru_cache(maxsize=4)
def _library(path):
    try:
        lib = load_library(path)
        lib.srl_sdk_output_abi_version.argtypes = []
        lib.srl_sdk_output_abi_version.restype = C.c_uint32
        if lib.srl_sdk_output_abi_version() != 1:
            raise RuntimeError('Unsupported Rust SDK polling ABI')
        lib.srl_sdk_output_parse.argtypes = [C.c_char_p, C.c_size_t, C.POINTER(_Request)]
        lib.srl_sdk_output_parse.restype = C.c_int32
        lib.srl_sdk_output_reply.argtypes = [C.c_char_p, C.c_size_t, C.c_int32, C.POINTER(_Field),
                                            C.c_size_t, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
        lib.srl_sdk_output_reply.restype = C.c_int32
        return lib
    except (OSError, AttributeError) as error:
        raise RuntimeError(f'Cannot load Rust SDK polling from {path}. Build with cargo build '
                           '--manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi') from error


def sdk_output_backend(selected=None):
    name = os.environ.get('SRANIPAL_LINUX_SDK_OUTPUTS', 'python') if selected is None else selected
    if name == 'rust':
        _library(str(default_library()))
    elif name != 'python':
        raise ValueError('SRANIPAL_LINUX_SDK_OUTPUTS must be python or rust')
    return name


class RustSdkOutputs:
    def __init__(self):
        self._lib = _library(str(default_library()))

    def handle(self, packet, backend):
        request = _Request()
        if self._lib.srl_sdk_output_parse(packet, len(packet), C.byref(request)):
            raise ValueError('Invalid multi-data descriptor array')
        ids = request.fields[:request.count]
        sizes_only = request.command == 18
        if sizes_only:
            status, result = backend.output_fields(request.module_id, ids, sizes_only=True)
        else:
            status, result = backend.output_fields(request.module_id, ids, sequence=request.sequence)
        status = index(status)
        if not -(1 << 31) <= status < 1 << 31:
            raise ValueError('SDK output status does not fit int32')
        fields = None
        length = 6
        count = 0
        if not status:
            count = request.count
            if len(result) != count:
                raise ValueError('SDK output field count differs from request')
            fields = (_Field * count)()
            length += 24 * count
            for i, value in enumerate(result):
                if sizes_only:
                    size = index(value)
                    if not 0 <= size < 1 << 64:
                        raise ValueError('SDK output size does not fit uint64')
                    fields[i].length = size
                else:
                    # ctypes keeps each immutable buffer alive until Rust finishes writing.
                    data = value if isinstance(value, bytes) else memoryview(value).tobytes()
                    fields[i] = _Field(data, len(data))
                    length += len(data)
        if length > 27_600_000 - 4:
            raise ValueError('SDK output exceeds the runtime transport limit')
        output = bytearray(length)
        target = (C.c_ubyte * length).from_buffer(output)
        written = C.c_size_t()
        code = self._lib.srl_sdk_output_reply(packet, len(packet), status, fields, count, target,
                                              length, C.byref(written))
        if code or written.value != length:
            raise RuntimeError(f'Rust SDK polling reply failed (code {code}, bytes {written.value})')
        return bytes(output)
