"""Native host calibration transactions. Commands and replies contain wire payloads."""
import ctypes as C
from dataclasses import dataclass
from functools import lru_cache
from threading import RLock
import weakref

from .calibration_results import CalibrationResult
from .rust_library import default_library, load_library


_STATES = ('idle', 'active', 'waiting', 'uncertain', 'disconnected')
_OPERATIONS = ('', 'start', 'stop', 'collect', 'discard', 'compute', 'retrieve',
               'retrieve_changed_profile', 'apply', 'clear', 'set_lens_configuration')


class _Snapshot(C.Structure):
    _fields_ = [('generation', C.c_uint64), ('deadline', C.c_double),
                ('state', C.c_uint32), ('next_id', C.c_uint32), ('has_last_reply', C.c_uint32),
                ('operation', C.c_uint32), ('previous_state', C.c_uint32),
                ('message_id', C.c_uint32), ('opcode', C.c_uint32)]


class _MappedStatus(C.Structure):
    _fields_ = [('has_result', C.c_uint32), ('stream_error', C.c_uint32), ('htc_error', C.c_int32)]


class _Outcome(C.Structure):
    _fields_ = [('kind', C.c_uint32), ('value', C.c_uint32)]


class _ReplyInfo(C.Structure):
    _fields_ = [('length', C.c_size_t), ('completed', C.c_uint32), ('status', C.c_uint32)]


class _ReadFailure(C.Structure):
    _fields_ = [('length', C.c_size_t), ('message_id', C.c_uint32), ('opcode', C.c_uint32)]


@dataclass(frozen=True)
class Pending:
    operation: str
    previous_state: str
    deadline: float
    message_id: int
    opcode: int


@dataclass(frozen=True)
class Snapshot:
    state: str
    next_id: int
    generation: int
    pending: Pending | None
    has_last_reply: bool


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    u32, handle, size, time, ptr = C.c_uint32, C.c_uint64, C.c_size_t, C.c_double, C.c_void_p
    signatures = {
        'create': [time, C.POINTER(handle)],
        'close': [handle],
        'snapshot': [handle, C.POINTER(_Snapshot)],
        'candidate': [handle, u32, C.POINTER(u32)],
        'begin': [handle, u32, u32, u32, u32, ptr, size, time],
        'accept': [handle, u32, u32, u32, ptr, size, time, C.POINTER(_Outcome)],
        'result_blob': [handle, ptr, size, C.POINTER(size)],
        'reply_for': [handle, u32, u32, ptr, size, C.POINTER(_ReplyInfo)],
        'failed_read': [handle, ptr, size, C.POINTER(_ReadFailure)],
        'expire': [handle, time, C.POINTER(u32)],
        'transport_failed': [handle, ptr, size],
        'disconnect': [handle],
        'reconcile': [handle, u32],
        'last_error': [ptr, size, C.POINTER(size)],
        'htc_from_stream_error': [u32],
        'htc_from_stop_restore': [u32],
        'response_status': [u32, u32, C.POINTER(_MappedStatus)],
    }
    try:
        for name, args in signatures.items():
            function = getattr(lib, 'srl_calibration_' + name)
            function.argtypes = args
            function.restype = C.c_int32
    except AttributeError as error:
        raise RuntimeError(f'Rust calibration ABI is missing from {path}. Rebuild sranipal-ffi '
                           'with cargo build --release --manifest-path rust/Cargo.toml -p sranipal-ffi '
                           'and select the rebuilt library.') from error
    return lib


def library(path=None):
    return _library(str(default_library() if path is None else path))


def _check(lib, code):
    if code == 0:
        return
    if code == 4:
        raise RuntimeError('Rust calibration session is closed')
    if code == 1:
        raise ValueError('Invalid Rust calibration ABI argument')
    if not 10 <= code <= 19:
        raise RuntimeError(f'Rust calibration ABI failed with status {code}')
    from .calibration import CalibrationError, CalibrationResponseExpired, InvalidProfileRead
    length = C.c_size_t()
    size_status = lib.srl_calibration_last_error(None, 0, C.byref(length))
    if size_status not in (0, 2):
        raise RuntimeError('Rust calibration error detail could not be read')
    data = C.create_string_buffer(length.value)
    if lib.srl_calibration_last_error(data, len(data), C.byref(length)) != 0:
        raise RuntimeError('Rust calibration error detail could not be copied')
    detail = data.raw.decode('utf-8')
    if code == 14:
        raise CalibrationResponseExpired(detail)
    if code == 16:
        raise InvalidProfileRead(detail)
    if code in (10, 15):
        raise ValueError(detail)
    raise CalibrationError(detail)


def _read(lib, function, args, meta, *, capacity=128):
    """Size a non-consuming lookup and retry with the same correlation arguments."""
    while True:
        buffer = C.create_string_buffer(capacity)
        status = function(*args, buffer, capacity, C.byref(meta))
        length = meta.value if isinstance(meta, C.c_size_t) else meta.length
        if status == 2 and length > capacity:
            capacity = length
            continue
        _check(lib, status)
        if length > capacity:
            raise RuntimeError('Invalid Rust calibration output length')
        return buffer[:length]


def _u32(value):
    if type(value) is not int or not 0 <= value <= 0xffffffff:
        raise ValueError('Expected a uint32 calibration value')
    return value


def _wire_payload(value, error):
    if type(value) is bytes:
        return value
    if not isinstance(value, bytes):
        raise ValueError(error)
    # ctypes receives the immutable buffer and its exact byte count together.
    return memoryview(value).tobytes()


def _flag(value):
    if type(value) is not bool:
        raise ValueError('Supply actual boolean device state')
    return int(value)


def _status_library(owner):
    return library() if owner is None else owner._lib


def htc_error_from_stream_engine(error, *, owner=None):
    if type(error) is not int or not -(1 << 31) <= error < (1 << 32):
        raise ValueError('Expected a signed or unsigned 32-bit error value')
    return _status_library(owner).srl_calibration_htc_from_stream_error(error & 0xffffffff)


def _response_status(opcode, status, owner):
    if type(opcode) is not int or not 0 <= opcode <= 0xffffffff:
        raise ValueError('Calibration response opcode is not source checked')
    mapped = _MappedStatus()
    lib = _status_library(owner)
    result = lib.srl_calibration_response_status(opcode, _u32(status), C.byref(mapped))
    if result == 1:
        raise ValueError('Calibration response opcode is not source checked')
    _check(lib, result)
    return mapped


def stream_error_from_calibration_response(opcode, status, *, owner=None):
    mapped = _response_status(opcode, status, owner)
    return mapped.stream_error if mapped.has_result else None


def htc_error_from_calibration_response(opcode, status, *, owner=None):
    mapped = _response_status(opcode, status, owner)
    return mapped.htc_error if mapped.has_result else None


def htc_error_from_stop_restore_response(status, *, owner=None):
    return _status_library(owner).srl_calibration_htc_from_stop_restore(_u32(status))


class RustCalibrationTransaction:
    def __init__(self, timeout):
        if isinstance(timeout, bool):
            raise ValueError('Timeout must be finite and positive')
        self._lib = library()
        self._lock = RLock()
        handle = C.c_uint64()
        _check(self._lib, self._lib.srl_calibration_create(timeout, C.byref(handle)))
        self._handle = handle.value
        self._finalizer = weakref.finalize(self, self._lib.srl_calibration_close, self._handle)

    def close(self):
        with self._lock:
            self._finalizer()

    def snapshot(self):
        snapshot = _Snapshot()
        _check(self._lib, self._lib.srl_calibration_snapshot(self._handle, C.byref(snapshot)))
        pending = None
        if snapshot.operation:
            pending = Pending(_OPERATIONS[snapshot.operation], _STATES[snapshot.previous_state],
                              snapshot.deadline, snapshot.message_id, snapshot.opcode)
        return Snapshot(_STATES[snapshot.state], snapshot.next_id, snapshot.generation, pending,
                        bool(snapshot.has_last_reply))

    def candidate(self, operation):
        identity = C.c_uint32()
        _check(self._lib, self._lib.srl_calibration_candidate(
            self._handle, _OPERATIONS.index(operation), C.byref(identity)))
        return identity.value

    def begin(self, operation, command, *, automatic, now):
        payload = _wire_payload(command.payload, 'Invalid command payload')
        with self._lock:
            _check(self._lib, self._lib.srl_calibration_begin(
                self._handle, _OPERATIONS.index(operation), _u32(command.opcode),
                _u32(command.message_id), _flag(automatic), payload, len(payload), now))

    def accept(self, reply, now):
        from .calibration import CalibrationReply
        if not isinstance(reply, CalibrationReply):
            raise TypeError('Expected CalibrationReply')
        payload = _wire_payload(reply.payload, 'Invalid device status/payload')
        result = _Outcome()
        with self._lock:
            _check(self._lib, self._lib.srl_calibration_accept(
                self._handle, _u32(reply.message_id), _u32(reply.opcode), _u32(reply.status),
                payload, len(payload), now, C.byref(result)))
            if result.kind == 0:
                return CalibrationResult(0)
            if result.kind == 1:
                return CalibrationResult(0, per_eye_result=result.value)
            if result.kind == 2:
                blob = _read(self._lib, self._lib.srl_calibration_result_blob, (self._handle,),
                             C.c_size_t(), capacity=len(payload))
                return CalibrationResult(0, blob=blob)
            if result.kind == 3:
                return CalibrationResult(result.value)
            raise RuntimeError('Invalid Rust calibration result kind')

    def reply_completed(self, message_id, opcode):
        """Correlate a waiter without copying a retained profile payload."""
        info = _ReplyInfo()
        status = self._lib.srl_calibration_reply_for(
            self._handle, _u32(message_id), _u32(opcode), None, 0, C.byref(info))
        if status == 2 and info.completed and info.length:
            return True
        _check(self._lib, status)
        return bool(info.completed)

    def reply_for(self, message_id, opcode):
        from .calibration import CalibrationReply
        info = _ReplyInfo()
        with self._lock:
            payload = _read(self._lib, self._lib.srl_calibration_reply_for,
                            (self._handle, _u32(message_id), _u32(opcode)), info)
        if info.completed:
            return CalibrationReply(message_id, opcode, info.status, payload)
        return None

    def failed_read(self):
        info = _ReadFailure()
        with self._lock:
            data = _read(self._lib, self._lib.srl_calibration_failed_read, (self._handle,), info)
        return (info.message_id, info.opcode, data.decode('utf-8')) if info.opcode else None

    def expire(self, now):
        expired = C.c_uint32()
        with self._lock:
            _check(self._lib, self._lib.srl_calibration_expire(self._handle, now, C.byref(expired)))
        return bool(expired.value)

    def transport_failed(self, read_error):
        detail = str.encode(read_error, 'utf-8')
        with self._lock:
            _check(self._lib, self._lib.srl_calibration_transport_failed(self._handle, detail, len(detail)))

    def disconnect(self):
        with self._lock:
            _check(self._lib, self._lib.srl_calibration_disconnect(self._handle))

    def reconcile(self, active):
        with self._lock:
            _check(self._lib, self._lib.srl_calibration_reconcile(self._handle, _flag(active)))
