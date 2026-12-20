"""Read-only Rust inventory and topology policy for the Vive Pro Eye."""
import ctypes as C
from functools import lru_cache
from itertools import islice
import os
from pathlib import Path
import struct

from .eye_discovery import (DiscoveryError, EyeDeviceNotFound, EyeHidCandidate,
                            EyeUsbCandidate, HidDeviceNotFound, TopologyRelationship)
from .rust_library import default_library
from .rust_usb_io import Response

_WORD = struct.Struct('<I')
_VISITOR = C.CFUNCTYPE(C.c_int32, C.c_void_p, C.c_size_t, C.c_void_p)
_MAX_PACKET = 32 * 1024 * 1024
_MAX_ENTRIES = 4096
_NULL_FIELD = _WORD.pack(0xffffffff)


@lru_cache(maxsize=4)
def _library(path):
    lib = C.CDLL(path)
    lib.srl_eye_discovery_abi_version.argtypes = []
    lib.srl_eye_discovery_abi_version.restype = C.c_uint32
    if lib.srl_eye_discovery_abi_version() != 1:
        raise RuntimeError('Unsupported native eye discovery ABI')
    signatures = {
        'srl_eye_inventory': [C.c_uint32, C.c_void_p, C.c_size_t, _VISITOR, C.c_void_p, C.POINTER(Response)],
        'srl_eye_select': [C.c_uint32, C.c_void_p, C.c_size_t, C.POINTER(Response)],
        'srl_eye_topology': [C.c_uint32, C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t, C.POINTER(Response)],
    }
    for symbol, args in signatures.items():
        fn = getattr(lib, symbol)
        fn.argtypes = args
        fn.restype = C.c_int32
    return lib


def library():
    return _library(str(default_library()))


def _path(value):
    raw = os.fsencode(Path(value))
    if len(raw) > 4096 or b'\0' in raw:
        raise ValueError('Invalid sysfs path')
    return raw


def _field(value):
    if not isinstance(value, str):
        raise TypeError('Expected a string field in eye discovery record')
    raw = value.encode('utf-8')
    if len(raw) > _MAX_PACKET - 4:
        raise ValueError('Eye discovery field is too large')
    return _WORD.pack(len(raw)) + raw


def _row(packet, count):
    fields = []
    at = 0
    for _ in range(count):
        if at + 4 > len(packet):
            raise RuntimeError('Truncated native eye inventory')
        size = _WORD.unpack_from(packet, at)[0]
        at += 4
        if size > len(packet) - at:
            raise RuntimeError('Invalid native eye inventory field')
        fields.append(packet[at:at+size].decode('utf-8'))
        at += size
    if at != len(packet):
        raise RuntimeError('Trailing native eye inventory fields')
    return fields


def _check(status, response):
    if status == 0:
        return
    if status == 1:
        raise ValueError('Invalid eye discovery input')
    if status == 12:
        raise OSError(response.errno, os.strerror(response.errno))
    if status == 23:
        raise DiscoveryError('Eye inventory exceeded its entry limit')
    raise RuntimeError(f'Native eye discovery failure: {status}')


def _inventory(kind, root, construct, fields):
    rows = []
    errors = []

    @_VISITOR
    def receive(data, size, _context):
        # Exceptions must be brought back across ctypes after the Rust call.
        try:
            if size > _MAX_PACKET or len(rows) >= _MAX_ENTRIES:
                raise RuntimeError('Invalid native eye inventory length')
            rows.append(construct(*_row(C.string_at(data, size), fields)))
            return 0
        except BaseException as error:
            errors.append(error)
            return 1

    raw = _path(root)
    result = Response()
    status = library().srl_eye_inventory(kind, C.c_char_p(raw), len(raw), receive, None, C.byref(result))
    if errors:
        raise errors[0]
    _check(status, result)
    if result.value != len(rows):
        raise RuntimeError('Invalid native eye inventory count')
    return rows


def discover_eye_usb(sysfs=Path('/sys')):
    return tuple(_inventory(1, sysfs, EyeUsbCandidate, 3))


def discover_eye_hid(sysfs=Path('/sys')):
    return tuple(_inventory(2, sysfs, EyeHidCandidate, 2))


def discover_eye_status_hid(sysfs=Path('/sys')):
    return tuple(_inventory(3, sysfs, EyeHidCandidate, 2))


def control_nodes(root=Path('/sys/class/hidraw')):
    return _inventory(4, root, str, 1)


def _select(kind, candidates, exact, hub):
    candidates = tuple(islice(candidates, _MAX_ENTRIES + 1))
    if len(candidates) > _MAX_ENTRIES:
        raise DiscoveryError('Eye inventory exceeded its entry limit')
    if hub is not None and not isinstance(hub, str):
        raise ValueError('Expected a USB hub port path such as 1-2.3')
    packet = bytearray()

    def append(record):
        if len(record) > _MAX_PACKET - len(packet):
            raise ValueError('Eye inventory packet is too large')
        packet.extend(record)

    for selector in (exact, hub):
        append(_NULL_FIELD if selector is None else _field(selector))
    append(_WORD.pack(len(candidates)))
    for candidate in candidates:
        fields = (candidate.sysfs_name, candidate.device_node, candidate.topology) if kind == 1 else (
            candidate.node, candidate.usb_topology)
        for field in fields:
            append(_field(field))
    result = Response()
    raw = bytes(packet)
    status = library().srl_eye_select(kind, C.c_char_p(raw), len(raw), C.byref(result))
    if status == 10:
        raise ValueError('Expected a USB hub port path such as 1-2.3')
    if status == 21:
        if kind == 1:
            raise EyeDeviceNotFound('No matching eye USB device')
        raise HidDeviceNotFound('No matching HTC control HID')
    if status == 22:
        name = 'eye USB device' if kind == 1 else 'HTC control HID'
        raise DiscoveryError(f'Expected exactly one matching {name}; found {result.value}')
    _check(status, result)
    if result.value >= len(candidates):
        raise RuntimeError('Invalid native eye selection index')
    return candidates[result.value]


def select_eye_usb(candidates, *, sysfs_name=None, hub=None):
    return _select(1, candidates, sysfs_name, hub)


def select_eye_hid(candidates, *, usb_topology=None, hub=None):
    return _select(2, candidates, usb_topology, hub)


def _topology(op, raw, capacity):
    output = C.create_string_buffer(capacity) if capacity else None
    result = Response()
    status = library().srl_eye_topology(op, C.c_char_p(raw), len(raw), output, capacity, C.byref(result))
    if status == 10:
        raise ValueError('Expected a USB hub port path such as 1-2.3' if op == 1 else 'Invalid USB topology')
    _check(status, result)
    if result.written > capacity or result.flags not in (0, 1):
        raise RuntimeError('Invalid native topology result')
    if result.flags:
        return C.string_at(output, result.written).decode('ascii'), result.value
    return None, None


def usb_hub_port(value):
    if not isinstance(value, str):
        raise ValueError('Expected a USB hub port path such as 1-2.3')
    _topology(1, value.encode('utf-8'), 0)
    return value


def topology_relationship(eye, hid):
    if not isinstance(eye, EyeUsbCandidate) or not isinstance(hid, EyeHidCandidate):
        raise TypeError('Expected eye USB and HTC HID candidates')
    raw = _field(eye.topology) + _field(hid.usb_topology)
    if len(raw) > _MAX_PACKET:
        raise ValueError('Eye topology packet is too large')
    prefix, distance = _topology(2, raw, len(eye.topology))
    return TopologyRelationship(eye, hid, prefix, distance)


def htc_usb_port(device, *, require_product=False):
    port, _ = _topology(4 if require_product else 3, _path(device), 255)
    return port
