"""ViveSR module registry backed by the optional Rust library."""
import ctypes as C
from dataclasses import dataclass
from functools import lru_cache
import struct
from threading import RLock
from types import MappingProxyType
import weakref

from .rust_library import default_library, load_library


class _Result(C.Structure):
    _fields_ = [('status', C.c_int32), ('module', C.c_int32), ('revision', C.c_uint64)]


@lru_cache(maxsize=4)
def _library(path):
    u32, i32, u64 = C.c_uint32, C.c_int32, C.c_uint64
    try:
        lib = load_library(path)
        lib.srl_registry_abi_version.argtypes = []
        lib.srl_registry_abi_version.restype = u32
        if lib.srl_registry_abi_version() != 2:
            raise RuntimeError('Unsupported Rust ViveSR module registry ABI')
        for name, args in {
            'create': [C.POINTER(u64)],
            'close': [u64],
            'apply': [u64, u32, i32, i32, i32, u32, C.POINTER(_Result)],
            'snapshot': [u64, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)],
        }.items():
            function = getattr(lib, 'srl_registry_' + name)
            function.argtypes = args
            function.restype = i32
    except (OSError, AttributeError) as error:
        raise RuntimeError(
            f'Cannot load the Rust ViveSR module registry from {path}: {error}. '
            'Build it with cargo build --manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi'
        ) from error
    return lib


def library():
    return _library(str(default_library()))


def _check(code):
    if code == 0:
        return
    if code == 1:
        raise ValueError('Invalid native registry arguments')
    if code == 4:
        raise OverflowError('Native module registry resources exhausted')
    if code == 5:
        raise RuntimeError('Native module registry is closed')
    raise RuntimeError(f'Native module registry failure {code}')


_HEADER = struct.Struct('<QQQIIII')
_MODULE = struct.Struct('<iiII')
_PID = struct.Struct('<I')
_LINK = struct.Struct('<ii')
_GENERATION = struct.Struct('<iQ')


@dataclass(frozen=True)
class _View:
    revision: int
    read_revision: int
    epoch: int
    active: bool
    modules: MappingProxyType
    kinds: MappingProxyType
    states: MappingProxyType
    owners: MappingProxyType
    links: frozenset
    generations: MappingProxyType


def _decode(data):
    revision, read_revision, epoch, active, module_count, link_count, generation_count = _HEADER.unpack_from(data)
    offset = _HEADER.size
    modules, kinds, states, owners = {}, {}, {}, {}
    for _ in range(module_count):
        kind, handle, state, pid_count = _MODULE.unpack_from(data, offset)
        offset += _MODULE.size
        pid_end = offset + pid_count * _PID.size
        if pid_end > len(data):
            raise ValueError('Truncated owner list')
        modules[kind] = handle
        kinds[handle] = kind
        states[handle] = state
        owners[handle] = frozenset(pid for pid, in _PID.iter_unpack(data[offset:pid_end]))
        offset = pid_end
    link_end = offset + link_count * _LINK.size
    if link_end + generation_count * _GENERATION.size != len(data):
        raise ValueError('Incorrect link or generation count')
    links = frozenset(_LINK.iter_unpack(data[offset:link_end]))
    generations = dict(_GENERATION.iter_unpack(data[link_end:]))
    return _View(revision, read_revision, epoch, bool(active), MappingProxyType(modules), MappingProxyType(kinds),
                 MappingProxyType(states), MappingProxyType(owners), links, MappingProxyType(generations))


def _signed_field(value, unknown):
    # No ctypes narrowing may turn an invalid identifier into an existing one.
    return value if -(1 << 31) <= value < 1 << 31 else unknown


class RustRuntimeModuleRegistry:
    """One native registry with a read-only snapshot shared across idle reads."""

    backend = 'rust'

    def __init__(self):
        self._lib = library()
        self._lock = RLock()
        self._revision = 0
        self._view = None
        handle = C.c_uint64()
        _check(self._lib.srl_registry_create(C.byref(handle)))
        self._handle = handle.value
        self._finalizer = weakref.finalize(self, self._lib.srl_registry_close, self._handle)

    def close(self):
        with self._lock:
            if self._finalizer.alive:
                _check(self._finalizer())
                self._view = None

    def _check_open(self):
        if not self._finalizer.alive:
            raise RuntimeError('Native module registry is closed')

    def _apply(self, operation, a=0, b=0, c=0, pid=0):
        with self._lock:
            self._check_open()
            out = _Result()
            _check(self._lib.srl_registry_apply(
                self._handle, operation, a, b, c, pid, C.byref(out)))
            if out.revision != self._revision:
                self._view = None
                self._revision = out.revision
            return out

    def _snapshot(self):
        with self._lock:
            self._check_open()
            if self._view is None:
                needed = C.c_size_t()
                _check(self._lib.srl_registry_snapshot(self._handle, None, 0, C.byref(needed)))
                while True:
                    raw = C.create_string_buffer(needed.value)
                    code = self._lib.srl_registry_snapshot(self._handle, raw, len(raw), C.byref(needed))
                    if code != 2:
                        _check(code)
                        break
                    if needed.value <= len(raw):
                        raise RuntimeError('Native registry reported an invalid snapshot size')
                try:
                    view = _decode(memoryview(raw).cast('B')[:needed.value])
                except (struct.error, ValueError) as error:
                    raise RuntimeError('Malformed native module registry snapshot') from error
                if view.revision != self._revision:
                    raise RuntimeError('Unexpected native module registry revision')
                self._view = view
            return self._view

    @property
    def revision(self):
        with self._lock:
            self._check_open()
            return self._revision

    @property
    def read_revision(self):
        return self._snapshot().read_revision

    @property
    def context_active(self):
        return self._snapshot().active

    @property
    def modules(self):
        return self._snapshot().modules

    @property
    def states(self):
        return self._snapshot().states

    @property
    def owners(self):
        return self._snapshot().owners

    @property
    def links(self):
        return self._snapshot().links

    def output_generation(self, kind):
        view = self._snapshot()
        return view.epoch, view.generations.get(kind, 0)

    def kind_for_handle(self, handle):
        return self._snapshot().kinds.get(handle)

    def create_context(self):
        return self._apply(1).status

    def destroy_context(self):
        return self._apply(2).status

    def create(self, kind):
        if not -(1 << 31) <= kind < 1 << 31:
            raise ValueError('Expected a signed 32-bit module kind')
        result = self._apply(3, kind)
        return result.status, result.module

    def command(self, command, handle, process_id=0):
        if type(process_id) is not int or not 0 <= process_id <= 0xffffffff:
            view = self._snapshot()
            if not view.active:
                return -2
            if handle not in view.states:
                return 1011
            raise ValueError('Expected an unsigned 32-bit process ID')
        return self._apply(4, _signed_field(handle, -1), _signed_field(command, -1), pid=process_id).status

    def link(self, source, destination, mode):
        return self._apply(5, _signed_field(source, -1), _signed_field(destination, -1),
                           _signed_field(mode, 2)).status
