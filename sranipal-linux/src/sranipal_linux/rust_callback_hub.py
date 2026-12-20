"""Send hosted SDK callback publications through the optional Rust runtime."""
import ctypes as C
from functools import lru_cache
import logging
import os
import weakref

from .rust_library import default_library, load_library


class _Field(C.Structure):
    _fields_ = [('data', C.c_char_p), ('length', C.c_size_t)]


_Ready = C.CFUNCTYPE(C.c_int32, C.c_void_p)


@lru_cache(maxsize=4)
def _library(path):
    try:
        lib = load_library(path)
        lib.srl_callback_abi_version.argtypes = []
        lib.srl_callback_abi_version.restype = C.c_uint32
        if lib.srl_callback_abi_version() != 1:
            raise RuntimeError('Unsupported Rust SDK callback ABI')
        for name, args in {
            'create': [C.c_int32, C.POINTER(C.c_uint64)],
            'close': [C.c_uint64],
            'invalidate': [C.c_uint64],
            'publish': [C.c_uint64, C.POINTER(_Field), C.c_size_t],
            'serve': [C.c_uint64, C.c_int32, _Ready, C.c_void_p],
        }.items():
            function = getattr(lib, 'srl_callback_' + name)
            function.argtypes = args
            function.restype = C.c_int32
    except (OSError, AttributeError) as error:
        raise RuntimeError(
            f'Cannot load Rust SDK callbacks from {path}: {error}. '
            'Build with cargo build --manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi'
        ) from error
    return lib


def callback_backend(backend=None):
    if backend is None:
        backend = os.environ.get('SRANIPAL_LINUX_CALLBACKS', 'python')
    if backend == 'rust':
        _library(str(default_library()))
    elif backend != 'python':
        raise ValueError('SRANIPAL_LINUX_CALLBACKS must be python or rust')
    return backend


def _check(code):
    if code == 0:
        return
    if code == 1:
        raise ValueError('Invalid SDK callback module, socket or publication fields')
    if code == 4:
        raise OverflowError('SDK callback resources exhausted')
    if code == 5:
        raise RuntimeError('SDK callback hub is closed')
    if code == 6:
        raise OSError('SDK callback peer protocol or socket error')
    raise RuntimeError(f'Native SDK callback failure {code}')


class RustCallbackHub:
    backend = 'rust'

    def __init__(self, kind):
        if not isinstance(kind, int) or not -(1 << 31) <= kind < 1 << 31:
            raise ValueError('Expected a signed SDK callback module kind')
        self._lib = _library(str(default_library()))
        handle = C.c_uint64()
        _check(self._lib.srl_callback_create(kind, C.byref(handle)))
        self._handle = handle.value
        self._finalizer = weakref.finalize(self, self._lib.srl_callback_close, self._handle)

    def publish(self, snapshot):
        fields = snapshot.fields
        if not isinstance(fields, (tuple, list)) or not 3 <= len(fields) <= 4:
            raise ValueError('Expected three or four SDK callback fields')
        spans = (_Field * len(fields))()
        for i, field in enumerate(fields):
            if type(field) is not bytes:
                raise ValueError('Expected immutable bytes for an SDK callback field')
            # c_char_p keeps the bytes alive; the explicit length includes embedded NULs.
            spans[i].data = field
            spans[i].length = len(field)
        _check(self._lib.srl_callback_publish(self._handle, spans, len(spans)))

    def invalidate(self):
        _check(self._lib.srl_callback_invalidate(self._handle))

    def close(self):
        _check(self._lib.srl_callback_close(self._handle))
        self._finalizer.detach()

    def serve_peer(self, peer, ready=None):
        """Serve a caller-owned socket until disconnect, retirement or peer error."""
        fd = peer.fileno()
        if not 0 <= fd < 1 << 31:
            raise ValueError('Expected an open SDK callback socket')
        predicate = _Ready()  # NULL accepts every candidate.
        if ready is not None:
            if not callable(ready):
                raise TypeError('Expected a callable SDK callback readiness check')
            reported_error = False

            @_Ready
            def predicate(_):
                nonlocal reported_error
                try:
                    return int(bool(ready()))
                except BaseException:
                    # Exceptions cannot propagate through a C callback. Suppress this
                    # frame and report the first failure on the serving thread.
                    if not reported_error:
                        reported_error = True
                        logging.getLogger(__name__).exception('SDK callback readiness check failed')
                    return 0

        code = self._lib.srl_callback_serve(self._handle, fd, predicate, None)
        if code != 5:  # Retirement between accepting the socket and starting serve.
            _check(code)
