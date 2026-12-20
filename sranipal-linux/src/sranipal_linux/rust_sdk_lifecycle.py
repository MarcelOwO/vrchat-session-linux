"""Native wire format for ViveSR module creation, lifecycle and linking."""
import ctypes as C
from functools import lru_cache
from operator import index

from .runtime_protocol import ModuleCommand
from .rust_library import load_library


class _Request(C.Structure):
    _fields_ = [('process_id', C.c_uint32), ('sequence', C.c_uint16), ('command', C.c_uint16),
                ('module', C.c_int16), ('destination', C.c_int16), ('mode', C.c_int16),
                ('reserved', C.c_uint16)]


@lru_cache(maxsize=4)
def _library(path):
    try:
        lib = load_library(path)
        lib.srl_sdk_lifecycle_abi_version.argtypes = []
        lib.srl_sdk_lifecycle_abi_version.restype = C.c_uint32
        if lib.srl_sdk_lifecycle_abi_version() != 1:
            raise RuntimeError('Unsupported Rust SDK module lifecycle ABI')
        lib.srl_sdk_lifecycle_parse.argtypes = [C.c_char_p, C.c_size_t, C.POINTER(_Request)]
        lib.srl_sdk_lifecycle_parse.restype = C.c_int32
        lib.srl_sdk_lifecycle_reply.argtypes = [C.c_char_p, C.c_size_t, C.c_int32, C.c_int32,
                                                C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
        lib.srl_sdk_lifecycle_reply.restype = C.c_int32
        return lib
    except (OSError, AttributeError) as error:
        raise RuntimeError(f'Cannot load Rust SDK module lifecycle from {path}. Build with cargo build '
                           '--manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi') from error


def _signed_result(value):
    value = index(value)
    if not -(1 << 31) <= value < 1 << 31:
        raise ValueError('SDK result does not fit int32')
    return value


class RustSdkLifecycle:
    def __init__(self, path):
        self._lib = _library(path)

    def handle(self, packet, backend):
        request = _Request()
        if self._lib.srl_sdk_lifecycle_parse(packet, len(packet), C.byref(request)):
            command = int.from_bytes(packet[6:8], 'little')
            kind = {10: 'module creation', 16: 'link'}.get(command, 'module lifecycle')
            raise ValueError(f'Expected a header-only {kind} request')
        created = 0
        if request.command == 10:
            status, created = backend.create_module(request.module)
        elif request.command == 16:
            status = backend.link_modules(request.module, request.destination, request.mode)
        else:
            command = ModuleCommand(request.command)
            if command in (ModuleCommand.START, ModuleCommand.STOP):
                status = backend.module_command(command, request.module, process_id=request.process_id)
            else:
                status = backend.module_command(command, request.module)
        reply = C.create_string_buffer(10)
        written = C.c_size_t()
        code = self._lib.srl_sdk_lifecycle_reply(packet, len(packet), _signed_result(status),
                                                 _signed_result(created), reply, len(reply), C.byref(written))
        if code or written.value != (10 if request.command == 10 else 6):
            raise RuntimeError(f'Rust SDK module lifecycle reply failed (code {code}, bytes {written.value})')
        return reply.raw[:written.value]
