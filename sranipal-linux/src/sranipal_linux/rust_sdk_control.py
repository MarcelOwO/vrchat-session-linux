"""ViveSR context, module and property requests decoded and encoded by Rust."""
import ctypes as C
from enum import IntEnum
from functools import lru_cache
from operator import index
import os

from .rust_library import default_library, load_library
from .rust_sdk_lifecycle import RustSdkLifecycle, _signed_result


class _Operation(IntEnum):
    REGISTER = 1
    DESTROY = 2
    GET_BOOL = 3
    SET_BOOL = 4
    GET_DOUBLE = 5
    SET_DOUBLE = 6
    GET_CALIBRATION = 7
    SET_CALIBRATION = 8
    UNSUPPORTED_CALIBRATION = 9
    GET_CLOCK = 10
    MODULE_INFO = 11


class _Request(C.Structure):
    _fields_ = [('double_value', C.c_double), ('process_id', C.c_uint32), ('handle', C.c_int32),
                ('point', C.c_float * 3), ('sequence', C.c_uint16), ('operation', C.c_uint16),
                ('module_id', C.c_int16), ('parameter', C.c_int16), ('bool_value', C.c_uint8),
                ('point_count', C.c_uint8), ('reserved', C.c_uint16)]


class _Value(C.Structure):
    _fields_ = [('double_value', C.c_double), ('low', C.c_uint32), ('high', C.c_uint32),
                ('handle', C.c_int32), ('bool_value', C.c_uint8), ('module_info', C.c_uint8 * 20),
                ('reserved', C.c_uint8 * 7)]


@lru_cache(maxsize=4)
def _library(path):
    try:
        lib = load_library(path)
        lib.srl_sdk_control_abi_version.argtypes = []
        lib.srl_sdk_control_abi_version.restype = C.c_uint32
        if lib.srl_sdk_control_abi_version() != 1:
            raise RuntimeError('Unsupported Rust SDK control ABI')
        lib.srl_sdk_control_parse.argtypes = [C.c_char_p, C.c_size_t, C.POINTER(_Request)]
        lib.srl_sdk_control_parse.restype = C.c_int32
        lib.srl_sdk_control_reply.argtypes = [C.c_char_p, C.c_size_t, C.c_int32, C.POINTER(_Value),
                                              C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
        lib.srl_sdk_control_reply.restype = C.c_int32
        return lib
    except (OSError, AttributeError) as error:
        raise RuntimeError(f'Cannot load Rust SDK control from {path}. Build with cargo build '
                           '--manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi') from error


def sdk_control_backend(selected=None):
    name = os.environ.get('SRANIPAL_LINUX_SDK_CONTROL', 'python') if selected is None else selected
    if name == 'rust':
        RustSdkControl()  # Check all control symbols before opening a tracking device.
    elif name != 'python':
        raise ValueError('SRANIPAL_LINUX_SDK_CONTROL must be python or rust')
    return name


def _clock_word(value):
    word = index(value)
    if not 0 <= word < 1 << 32:
        raise ValueError('SDK clock word does not fit uint32')
    return word


class RustSdkControl:
    def __init__(self):
        path = str(default_library())
        self._lib = _library(path)
        self.lifecycle = RustSdkLifecycle(path)

    def handle(self, packet, backend, *, on_create=None, on_destroy=None):
        if 10 <= int.from_bytes(packet[6:8], 'little') <= 16:
            return self.lifecycle.handle(packet, backend)
        request = _Request()
        if self._lib.srl_sdk_control_parse(packet, len(packet), C.byref(request)):
            raise ValueError('Invalid ViveSR context or module control request')
        op = _Operation(request.operation)
        value = None
        notify = None
        module, parameter = request.module_id, request.parameter
        if op == _Operation.REGISTER:
            status = backend.create_context('', 0)
            notify = on_create
        elif op == _Operation.DESTROY:
            status = backend.destroy_context()
            notify = on_destroy
        elif op == _Operation.GET_BOOL:
            status, flag = backend.get_bool(module, parameter)
            value = _Value(bool_value=bool(flag))
        elif op == _Operation.SET_BOOL:
            status = backend.set_bool(module, parameter, request.bool_value)
        elif op == _Operation.GET_DOUBLE:
            status, sensitivity = backend.gaze_parameter(module, parameter, None)
            value = _Value(double_value=sensitivity)
        elif op == _Operation.SET_DOUBLE:
            status, _ = backend.gaze_parameter(module, parameter, request.double_value)
        elif op == _Operation.GET_CALIBRATION:
            status, handle = backend.calibration(module, parameter, 0, ())
            value = _Value(handle=_signed_result(handle))
        elif op == _Operation.SET_CALIBRATION:
            point = tuple(request.point[:request.point_count])
            status, _ = backend.calibration(module, parameter, request.handle, point)
        elif op == _Operation.UNSUPPORTED_CALIBRATION:
            status = 1
        elif op == _Operation.GET_CLOCK:
            status, low, high = backend.get_clock_words(module, parameter)
            value = _Value(low=_clock_word(low), high=_clock_word(high))
        elif op == _Operation.MODULE_INFO:
            status, info = backend.get_module_info(module)
            value = _Value()
            value.module_info[:] = info.record
        else:
            raise RuntimeError(f'Unhandled Rust SDK control operation {op}')

        reply = C.create_string_buffer(26)
        written = C.c_size_t()
        code = self._lib.srl_sdk_control_reply(packet, len(packet), _signed_result(status), value,
                                               reply, len(reply), C.byref(written))
        if code or not 6 <= written.value <= len(reply):
            raise RuntimeError(f'Rust SDK control reply failed (code {code}, bytes {written.value})')
        if notify is not None:
            notify(status)
        return reply.raw[:written.value]
