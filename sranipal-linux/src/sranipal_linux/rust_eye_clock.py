"""Stateless binding for Rust eye-service clock decisions."""
import ctypes as C
from functools import lru_cache
import threading

from .rust_library import default_library, load_library


class _Schedule(C.Structure):
    _fields_ = [('next_sync', C.c_double), ('pending_token', C.c_uint64),
                ('pending_attempts', C.c_uint32), ('has_next_sync', C.c_uint32)]


class _Decision(C.Structure):
    _fields_ = [('schedule', _Schedule), ('completion_token', C.c_uint64),
                ('completion_status', C.c_int32), ('due', C.c_uint32)]


@lru_cache(maxsize=4)
def _library(path):
    lib = load_library(path)
    u32, u64, double = C.c_uint32, C.c_uint64, C.c_double
    state, result = C.POINTER(_Schedule), C.POINTER(_Decision)
    signatures = {
        'srl_eye_clock_begin': [state, double, u64, u32, result],
        'srl_eye_clock_finish': [state, u32, double, double, u32, result],
        'srl_eye_clock_gate': [u32, u32, u64, u64, u32, double],
        'srl_eye_clock_pump': [u32, u32, double, double],
    }
    for name, args in signatures.items():
        fn = getattr(lib, name)
        fn.argtypes = args
        fn.restype = C.c_int32
    return lib


def _uint(value, bits, minimum=0):
    # ctypes silently narrows integers; a wrapped token could complete another request.
    if type(value) is not int or not minimum <= value < (1 << bits):
        raise ValueError(f'Expected an unsigned {bits}-bit integer >= {minimum}')
    return value


def _flag(value):
    if type(value) is not bool:
        raise ValueError('Expected a boolean clock flag')
    return value


def _seconds(value):
    if type(value) not in (int, float):
        raise ValueError('Expected a numeric clock time')
    return value


class _Buffers(threading.local):
    def __init__(self):
        self.state = _Schedule()
        self.result = _Decision()
        self.state_ptr = C.pointer(self.state)
        self.result_ptr = C.pointer(self.result)

    def prepare(self, next_sync, pending):
        if pending is None:
            token = attempts = 0
        else:
            token, attempts = pending
            _uint(token, 64, 1)
            _uint(attempts, 32)
        self.state.next_sync = 0.0 if next_sync is None else _seconds(next_sync)
        self.state.has_next_sync = next_sync is not None
        self.state.pending_token = token
        self.state.pending_attempts = attempts

    def pending(self):
        state = self.result.schedule
        return (state.pending_token, state.pending_attempts) if state.pending_token else None


_OUTCOMES = {'accepted': 0, 'slow': 1, 'no-sample': 2, 'not-submitted': 3}
_GATES = ('allow', 'unsynchronized', 'stale')
_PUMP = ('wait', 'sync', 'poll')


class RustEyeClock:
    """No retained scheduling state. Reuse per-thread ABI storage across service turns."""
    backend = "rust"

    def __init__(self):
        self._lib = _library(str(default_library()))
        self._buffers = _Buffers()

    def begin(self, next_sync, pending, now, new_token, waiting):
        buffers = self._buffers
        buffers.prepare(next_sync, pending)
        token = 0 if new_token is None else _uint(new_token, 64, 1)
        if self._lib.srl_eye_clock_begin(buffers.state_ptr, _seconds(now), token,
                                         _flag(waiting), buffers.result_ptr):
            raise ValueError('Invalid eye clock schedule or sample time')
        return buffers.pending(), bool(buffers.result.due)

    def finish(self, next_sync, pending, outcome, now, interval, limit):
        buffers = self._buffers
        buffers.prepare(next_sync, pending)
        if outcome not in _OUTCOMES:
            raise ValueError('Unknown eye clock transfer outcome')
        if self._lib.srl_eye_clock_finish(buffers.state_ptr, _OUTCOMES[outcome], _seconds(now),
                                          _seconds(interval), _uint(limit, 32), buffers.result_ptr):
            raise ValueError('Invalid eye clock exchange or attempt limit')
        result = buffers.result
        completion = ((result.completion_token, result.completion_status)
                      if result.completion_token else None)
        return (result.schedule.next_sync if result.schedule.has_next_sync else None,
                buffers.pending(), completion)

    def gate(self, has_offset, selected_after_us, now_us, max_age):
        selected = 0 if selected_after_us is None else _uint(selected_after_us, 64)
        maximum = 0.0 if max_age is None else _seconds(max_age)
        code = self._lib.srl_eye_clock_gate(_flag(has_offset), selected_after_us is not None,
                                            selected, _uint(now_us, 64), max_age is not None, maximum)
        if not 0 <= code < len(_GATES):
            raise ValueError('Invalid eye clock age limit')
        return _GATES[code]

    def pump_action(self, streaming, poll_due, now, deadline):
        code = self._lib.srl_eye_clock_pump(_flag(streaming), _flag(poll_due), _seconds(now),
                                            _seconds(deadline))
        if not 0 <= code < len(_PUMP):
            raise ValueError('Invalid eye clock time or step deadline')
        return _PUMP[code]
