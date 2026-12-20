"""Bind the read-only platform metadata sequence used during eye startup."""
import ctypes as C
from functools import lru_cache
import json
import weakref

from .eye_capture import ProtocolError
from .rust_library import default_library, load_library
from .tobii_protocol import MAX_MESSAGE_BYTES
from .tracker_state import TrackerState, TrackerStateObservations

_INITIAL_CAPACITY_LIMIT = 128 * 1024


class _Reply(C.Structure):
    _fields_ = [('written', C.c_size_t), ('next_opcode', C.c_uint32)]


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    try:
        bindings = (
            (lib.srl_startup_metadata_create, [C.c_uint32, C.c_void_p, C.c_size_t,
                                               C.c_uint32, C.POINTER(C.c_uint64)]),
            (lib.srl_startup_metadata_accept, [C.c_uint64, C.c_uint32, C.c_void_p, C.c_size_t,
                                               C.c_void_p, C.c_size_t, C.POINTER(_Reply)]),
            (lib.srl_startup_metadata_close, [C.c_uint64]),
        )
    except AttributeError as error:
        raise RuntimeError(f'Rust eye startup metadata ABI is missing from {path}. Rebuild sranipal-ffi '
                           'with cargo build --release --manifest-path rust/Cargo.toml -p sranipal-ffi '
                           'and select the rebuilt library.') from error
    for fn, args in bindings:
        fn.argtypes = args
        fn.restype = C.c_int32
    return lib


def library():
    return _library(str(default_library()))


def _abi_error(status):
    if status == 4:
        raise RuntimeError('Rust startup metadata session is closed')
    raise RuntimeError(f'Rust startup metadata ABI failed with status {status}')


def _protocol_error(opcode, detail):
    if opcode == 1200:
        from .eye_session import EyeSessionError
        raise EyeSessionError(f'Invalid stream catalogue (opcode 1200): {detail}')
    raise ProtocolError(detail)


class RustStartupMetadata:
    def __init__(self, version, expected_serial, discover_streams):
        if type(version) is not int or not 0 <= version <= 0xffffffff:
            raise ValueError('Expected a negotiated uint32 protocol version')
        if type(discover_streams) is not bool:
            raise ValueError('Expected a boolean stream discovery flag')
        if expected_serial is not None and (not isinstance(expected_serial, str) or not expected_serial
                or len(expected_serial) > 4096 or not expected_serial.isascii() or '\0' in expected_serial):
            raise ValueError('Expected unit serial must be nonempty bounded ASCII')
        serial = expected_serial.encode('ascii') if expected_serial is not None else None
        self._lib = library()
        handle = C.c_uint64()
        status = self._lib.srl_startup_metadata_create(version, C.c_char_p(serial), len(serial or b''),
                                                       discover_streams, C.byref(handle))
        if status:
            _abi_error(status)
        try:
            self._id = handle.value
            self._version = version
            self._finalizer = weakref.finalize(self, self._lib.srl_startup_metadata_close, self._id)
        except BaseException:
            self._lib.srl_startup_metadata_close(handle.value)
            raise

    def close(self):
        self._finalizer()

    def accept(self, opcode, payload):
        """Return the next query (zero on completion) and the public Python value."""
        if type(opcode) is not int or not 0 <= opcode <= 0xffffffff:
            raise ValueError('Expected a uint32 metadata opcode')
        if not isinstance(payload, bytes) or len(payload) > MAX_MESSAGE_BYTES - 26:
            _protocol_error(opcode, 'Invalid startup metadata payload')
        # Projected tracker fields and stream catalogues are bounded by the
        # on-device decoder arena. Allow for JSON escaping of control bytes.
        capacity = min(_INITIAL_CAPACITY_LIMIT, len(payload) * 6 + 4096)
        reply = _Reply()
        def call(capacity):
            output = C.create_string_buffer(capacity)
            status = self._lib.srl_startup_metadata_accept(self._id, opcode, C.c_char_p(payload), len(payload),
                                                           output, capacity, C.byref(reply))
            return status, output

        status, output = call(capacity)
        if status == 2 and capacity < reply.written <= 8 * MAX_MESSAGE_BYTES:
            # The C ABI preserves the pending operation on an undersized result.
            capacity = reply.written
            status, output = call(capacity)
        if status not in (0, 10, 11, 12, 13):
            _abi_error(status)
        if reply.written > capacity:
            raise RuntimeError('Invalid Rust startup metadata response length')
        data = output[:reply.written]
        if status:
            from .eye_session import EyeSessionError
            if status == 12:
                error = EyeSessionError(f'Tracker properties require protocol 65540 or newer; '
                                        f'device selected {self._version}')
                error.unit_info = json.loads(data)
                raise error
            detail = data.decode('utf-8')
            if status == 11:
                _protocol_error(opcode, detail)
            raise EyeSessionError(detail)
        value = json.loads(data)
        if opcode == 1490:
            observed = TrackerStateObservations(value['power_save_active'], value['device_paused'],
                                                value['calibration_active'])
            state = TrackerState(observed.calibration_active, tuple(map(tuple, value['fields'])))
            value = (state, observed)
        elif opcode == 1200:
            value = tuple(value)
        return reply.next_opcode, value
