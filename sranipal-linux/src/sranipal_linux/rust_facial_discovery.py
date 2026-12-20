"""Native facial inventory/selection. Only explicit probe/auto calls open nodes."""
import ctypes as C
from functools import lru_cache
import os
from pathlib import Path
import struct
from .rust_library import default_library
from .rust_usb_io import Response
from .lip_discovery import FacialCameraCandidate, FacialDiscoveryError, FacialCameraNotFound
from .rust_v4l2 import _status as _capture_status

_LIMIT = 32 * 1024 * 1024

@lru_cache(maxsize=4)
def _library(path):
    lib = C.CDLL(path)
    lib.srl_facial_discovery_abi_version.argtypes = []
    lib.srl_facial_discovery_abi_version.restype = C.c_uint32
    if lib.srl_facial_discovery_abi_version() != 1:
        raise RuntimeError('Unsupported native facial discovery ABI')
    for name, args in {
        'srl_facial_discover': [C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t, C.POINTER(Response)],
        'srl_facial_metadata': [C.c_uint32, C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t, C.POINTER(Response)],
        'srl_facial_probe': [C.c_void_p, C.c_size_t, C.POINTER(Response)],
        'srl_facial_select': [C.c_void_p, C.c_size_t, C.c_uint32, C.c_uint32, C.c_void_p, C.c_size_t, C.POINTER(Response)],
    }.items():
        fn = getattr(lib, name); fn.argtypes = args; fn.restype = C.c_int32
    return lib


def library():
    return _library(str(default_library()))


def _status(status, response):
    if status == 21: raise FacialCameraNotFound('No matching facial-camera candidate or single-plane streaming camera')
    if status == 22: raise FacialDiscoveryError('Expected one facial-camera candidate; found multiple candidates')
    if status == 23: raise FacialCameraNotFound('Camera driver could not confirm the requested capture format with TRY_FMT')
    if status == 24: raise FacialDiscoveryError('No camera at the original interface')
    _capture_status(status, response)


def record(candidate, *, sysfs='/sys'):
    if not isinstance(candidate, FacialCameraCandidate): raise TypeError('Expected a discovered facial camera')
    if candidate.video_index is not None and (type(candidate.video_index) is not int or not 0 <= candidate.video_index <= 0xffffffff):
        raise ValueError('Native camera index must fit an unsigned 32-bit integer')
    if candidate.usb_serial is not None and not isinstance(candidate.usb_serial, bytes): raise TypeError('Expected serial bytes')
    fields = (candidate.node, candidate.sysfs_device, candidate.usb_id or '', candidate.name,
              '-' if candidate.video_index is None else str(candidate.video_index),
              '-' if candidate.usb_serial is None else candidate.usb_serial.hex(), os.fspath(sysfs))
    if any(not isinstance(field, str) or '\0' in field for field in fields): raise ValueError('Invalid facial identity')
    raw = '\0'.join(fields).encode('utf-8')
    if len(raw) > 20000: raise ValueError('Facial identity too large')
    return raw


def _decode(packet):
    if len(packet) < 4: raise RuntimeError('Short native inventory')
    count, = struct.unpack_from('<I', packet)
    if count > 1024: raise RuntimeError('Native inventory too large')
    at = 4; cameras = []
    for _ in range(count):
        if len(packet) - at < 8: raise RuntimeError('Short native inventory header')
        rank, size = struct.unpack_from('<II', packet, at); at += 8
        if size > 20000 or size > len(packet) - at: raise RuntimeError('Invalid native camera record')
        fields = packet[at:at+size].decode('utf-8').split('\0'); at += size
        if len(fields) != 7: raise RuntimeError('Invalid native camera identity')
        node, interface, usb, name, index, serial, _root = fields
        cameras.append(FacialCameraCandidate(node, usb or None, name, rank, interface,
                                            None if index == '-' else int(index),
                                            None if serial == '-' else bytes.fromhex(serial)))
    if at != len(packet): raise RuntimeError('Trailing native inventory data')
    return tuple(cameras)


def discover(sysfs=Path('/sys')):
    root = os.fspath(sysfs)
    if not isinstance(root, str) or '\0' in root: raise ValueError('Invalid sysfs root')
    raw = root.encode('utf-8'); lib = library(); capacity = 16384
    # A short result is a completed sysfs-only snapshot. A larger-buffer retry
    # is a fresh observation, so growth cannot produce a partial returned list.
    for _ in range(12):
        output = C.create_string_buffer(capacity); response = Response()
        status = lib.srl_facial_discover(C.c_char_p(raw), len(raw), output, capacity, C.byref(response))
        if status == 6:
            if not capacity < response.written <= _LIMIT: raise RuntimeError('Invalid native inventory capacity')
            capacity = min(_LIMIT, max(response.written, capacity * 2)); continue
        _status(status, response)
        if response.written > capacity: raise RuntimeError('Invalid native inventory length')
        return _decode(output.raw[:response.written])
    raise FacialDiscoveryError('Facial camera inventory kept growing during discovery')


def metadata(candidate, *, priority=False):
    raw = record(candidate); output = C.create_string_buffer(64); response = Response()
    _status(library().srl_facial_metadata(int(priority), C.c_char_p(raw), len(raw), output, 64, C.byref(response)), response)
    if priority: return response.value if response.flags else None
    if response.written != 64: raise RuntimeError('Invalid camera fingerprint length')
    return output.raw.decode('ascii')


def probe(candidate):
    raw = record(candidate); response = Response()
    _status(library().srl_facial_probe(C.c_char_p(raw), len(raw), C.byref(response)), response)
    if response.flags not in (0, 1) or response.value not in (0, 1): raise RuntimeError('Invalid native format result')
    return bool(response.value) if response.flags else None


def select(candidates, *, node=None, require_confirmed_format=False, original=None):
    cameras = tuple(candidates)
    if len(cameras) > 1024: raise ValueError('Facial inventory too large')
    if type(require_confirmed_format) is not bool: raise ValueError('Expected explicit format policy')
    raw = bytearray(struct.pack('<I', len(cameras)))
    for camera in cameras:
        encoded = record(camera)
        if type(camera.priority) is not int or not 0 <= camera.priority <= 0xffffffff: raise ValueError('Invalid camera rank')
        raw += struct.pack('<II', camera.priority, len(encoded)) + encoded
    if len(raw) > _LIMIT: raise ValueError('Facial inventory too large')
    if original is not None: mode, selector = 3, record(original)
    elif node == 'auto': mode, selector = 2, b''
    elif node is None: mode, selector = 0, b''
    elif isinstance(node, str) and '\0' not in node: mode, selector = 1, node.encode('utf-8')
    else: raise ValueError('Invalid camera node')
    response = Response(); packet = bytes(raw)
    _status(library().srl_facial_select(C.c_char_p(packet), len(packet), mode,
                                      int(require_confirmed_format) if mode == 2 else 0,
                                      C.c_char_p(selector), len(selector), C.byref(response)), response)
    if response.value >= len(cameras): raise RuntimeError('Invalid selected camera index')
    return cameras[response.value]
