"""Serve SDK callbacks from frame files through the optional Rust runtime."""
import ctypes as C
from functools import lru_cache
import os

from .frames import frame_directory
from .rust_library import default_library, load_library


_State = C.CFUNCTYPE(C.c_int32, C.c_void_p, C.POINTER(C.c_uint64))
_VERSIONS = {'lip-v1': 1, 'lip': 2}


@lru_cache(maxsize=4)
def _library(path):
    try:
        lib = load_library(path)
        lib.srl_file_callback_abi_version.argtypes = []
        lib.srl_file_callback_abi_version.restype = C.c_uint32
        if lib.srl_file_callback_abi_version() != 1:
            raise RuntimeError('Unsupported Rust file callback ABI')
        lib.srl_file_callback_serve.argtypes = [
            C.c_int32, C.c_char_p, C.c_size_t, C.c_int32,
            C.POINTER(C.c_int32), C.c_size_t, _State, C.c_void_p,
        ]
        lib.srl_file_callback_serve.restype = C.c_int32
    except (OSError, AttributeError) as error:
        raise RuntimeError(
            f'Cannot load Rust file-backed SDK callbacks from {path}: {error}. '
            'Build with cargo build --manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi'
        ) from error
    return lib


class RustFileCallbacks:
    def __init__(self):
        self._lib = _library(str(default_library()))

    def serve_peer(self, peer, kind, camera_versions, state):
        """Serve this socket with its own file cursor until disconnect or retirement."""
        fd = peer.fileno()
        if type(fd) is not int or not 0 <= fd < 1 << 31:
            raise ValueError('Expected an open SDK callback socket')
        if type(kind) is not int or kind not in (9, 10, 11, 12, 14, 15):
            raise ValueError('Expected a camera or predictor callback module')
        if not callable(state):
            raise TypeError('Expected a callable file callback state check')
        if not isinstance(camera_versions, (list, tuple)) or len(camera_versions) > 2:
            raise ValueError('Expected an ordered list of facial camera sources')
        try:
            sources = [_VERSIONS[name] for name in camera_versions]
        except (TypeError, KeyError) as error:
            raise ValueError('Expected lip or lip-v1 camera source') from error
        versions = (C.c_int32 * len(sources))(*sources)
        directory = os.fsencode(frame_directory())
        failure = None

        @_State
        def snapshot(_, generation):
            nonlocal failure
            try:
                alive, running, epoch = state()
                if type(alive) is not bool or type(running) is not bool:
                    raise ValueError('Expected boolean file callback lifetime and readiness')
                if type(epoch) is not int or not 0 <= epoch < 1 << 64:
                    raise ValueError('Expected an unsigned 64-bit file callback generation')
                generation[0] = epoch
                return (2 if running else 1) if alive else 0
            except BaseException as error:
                # ctypes cannot propagate exceptions across a C callback. Retire
                # this connection, then re-raise on the original serving thread.
                failure = error
                return -1

        status = self._lib.srl_file_callback_serve(
            fd, directory, len(directory), kind, versions, len(versions), snapshot, None,
        )
        if failure is not None:
            raise failure
        if status == 1:
            raise ValueError('Invalid file callback directory, module or camera sources')
        if status == 4:
            raise MemoryError('SDK file callback resources exhausted')
        if status == 6:
            raise OSError('SDK file callback peer protocol or socket error')
        if status != 0:
            raise RuntimeError(f'Rust file callback failed with status {status}')
