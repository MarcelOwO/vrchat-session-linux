"""Single-snapshot native calibration archive I/O and restore decisions."""
import ctypes as C
from functools import lru_cache
import os

from .rust_library import default_library, load_library


class _Bytes(C.Structure):
    _fields_ = [('data', C.c_void_p), ('length', C.c_size_t)]

    @classmethod
    def of(cls, value):
        if value is None:
            return cls(None, 0)
        if type(value) is not bytes:
            if not isinstance(value, bytes):
                raise ValueError('Expected a byte string')
            value = memoryview(value).tobytes()
        # The cast retains the bytes object for the whole ctypes call.
        return cls(C.cast(C.c_char_p(value), C.c_void_p), len(value))

    def copy(self, limit):
        if self.length > limit or (self.length and not self.data):
            raise RuntimeError('Invalid native profile field length')
        return C.string_at(self.data, self.length) if self.length else b''


class _Record(C.Structure):
    _fields_ = [('identity', _Bytes), ('blob', _Bytes), ('metadata', _Bytes),
                ('has_id', C.c_uint32), ('profile_id', C.c_uint32)]


class _Error(C.Structure):
    _fields_ = [('os_errno', C.c_int32), ('text', C.c_char * 256)]


_Visitor = C.CFUNCTYPE(C.c_int32, C.POINTER(_Record), C.c_void_p)


@lru_cache(maxsize=8)
def _configure(lib):
    u32, error_ptr = C.c_uint32, C.POINTER(_Error)
    try:
        version = lib.srl_profile_abi_version
        version.argtypes = []
        version.restype = u32
        if version() != 1:
            raise RuntimeError('Unsupported Rust calibration profile ABI')
        for name, arguments, result in (
                ('load', [u32, _Bytes, _Bytes, u32, _Visitor, C.c_void_p, error_ptr], C.c_int32),
                ('save', [_Bytes, _Bytes, _Bytes, u32, u32, u32, error_ptr], C.c_int32),
                ('startup', [u32, u32], u32),
                ('stop', [u32, u32, u32, _Bytes, u32, u32, _Bytes, C.POINTER(u32), error_ptr], C.c_int32)):
            fn = getattr(lib, 'srl_profile_' + name)
            fn.argtypes = arguments
            fn.restype = result
    except AttributeError as error:
        raise RuntimeError('Rust calibration profile ABI is missing. Rebuild sranipal-ffi '
                           'with cargo build --release --manifest-path rust/Cargo.toml -p sranipal-ffi '
                           'and select the rebuilt library.') from error
    return lib


def library(path=None, *, owner=None):
    if owner is not None:
        return _configure(owner._lib)
    return _configure(load_library(str(default_library() if path is None else path)))


def _check(code, error, path=None):
    if code == 0:
        return
    if code == 1:
        raise ValueError('Invalid native calibration profile argument')
    if code == 2:
        raise ValueError(error.text.decode('utf-8'))
    if code == 3 and error.os_errno > 0:
        raise OSError(error.os_errno, os.strerror(error.os_errno), path)
    raise RuntimeError(f'Native calibration profile ABI failed with status {code}')


def _id(value):
    if type(value) is not int or not 0 <= value <= 0xffffffff:
        raise ValueError('Profile identifiers must be uint32')
    return value


def _optional_id(value):
    return (0, 0) if value is None else (1, _id(value))


def _serial(value):
    if value is not None and not isinstance(value, str):
        raise ValueError('A stable device identity is required')
    return _Bytes.of(None if value is None else str.encode(value, 'utf-8'))


def _load(kind, source, identity, bound, owner):
    from .calibration_results import CalibrationArchive, MAX_BLOB_BYTES
    from .windows_calibration_profile import MAX_METADATA, WindowsCalibrationProfile

    path = None if kind == 3 else os.fspath(source)
    source_bytes = _Bytes.of(source if kind == 3 else os.fsencode(path))
    snapshot = None
    callback_error = None

    @_Visitor
    def receive(record, _context):
        nonlocal snapshot, callback_error
        try:
            if snapshot is not None or not record:
                raise RuntimeError('Invalid native profile snapshot')
            row = record.contents
            if row.has_id not in (0, 1):
                raise RuntimeError('Invalid native calibration profile ID')
            serial = row.identity.copy(4 * 512).decode('utf-8')
            blob = row.blob.copy(MAX_BLOB_BYTES)
            profile_id = row.profile_id if row.has_id else None
            if kind == 1:
                if row.metadata.length:
                    raise RuntimeError('Unexpected metadata in native archive')
                snapshot = CalibrationArchive(serial, blob, profile_id)
            else:
                metadata = row.metadata.copy(MAX_METADATA)
                if profile_id is None or not metadata:
                    raise RuntimeError('Missing native Windows calibration profile fields')
                snapshot = WindowsCalibrationProfile(profile_id, metadata, CalibrationArchive(serial, blob))
            return 0
        except BaseException as error:
            callback_error = error
            return 1

    detail = _Error()
    result = library(owner=owner).srl_profile_load(kind, source_bytes, _serial(identity), int(bound),
                                                  receive, None, C.byref(detail))
    if callback_error is not None:
        raise callback_error
    _check(result, detail, path)
    if snapshot is None:
        raise RuntimeError('Native profile reader returned no snapshot')
    return snapshot


def load_archive(path, *, device_identity=None, bound=False, owner=None):
    return _load(1, path, device_identity, bound, owner)


def load_windows(path, *, device_identity, owner=None):
    return _load(2, path, device_identity, False, owner)


def decode_windows(data, *, device_identity, owner=None):
    return _load(3, data, device_identity, False, owner)


def save_archive(archive, path, *, replace=False, owner=None):
    present, profile_id = _optional_id(archive.profile_id)
    path = os.fspath(path)
    detail = _Error()
    code = library(owner=owner).srl_profile_save(
        _Bytes.of(os.fsencode(path)), _serial(archive.device_identity), _Bytes.of(archive.blob),
        present, profile_id, int(bool(replace)), C.byref(detail))
    _check(code, detail, path)


def startup_profile_action(device_id, local_id, *, owner=None):
    if any(type(value) is not int or not 0 <= value <= 0xffffffff for value in (device_id, local_id)):
        raise ValueError('Startup calibration IDs must be observed uint32 values')
    action = library(owner=owner).srl_profile_startup(device_id, local_id)
    return ('unchanged', 'apply', 'start_stop')[action]


def restore_blob(device_id, local_id, archive, identity, *, owner=None):
    device_flag, device_value = _optional_id(device_id)
    archive_flag, archive_value = _optional_id(archive.profile_id if archive is not None else None)
    archive_serial = archive.device_identity if archive is not None else None
    apply = C.c_uint32()
    detail = _Error()
    code = library(owner=owner).srl_profile_stop(
        device_flag, device_value, _id(local_id), _serial(archive_serial), archive_flag, archive_value,
        _serial(identity if isinstance(identity, str) else None), C.byref(apply), C.byref(detail))
    _check(code, detail)
    return archive.blob if apply.value else None
