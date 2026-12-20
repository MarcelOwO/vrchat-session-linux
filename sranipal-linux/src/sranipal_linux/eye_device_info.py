# SPDX-License-Identifier: GPL-3.0-only
"""Bounded eye USB device-info parsing for the ReVision and platform-service profiles."""
import struct
from .eye_capture import ProtocolError, _Reader, validate_device_info

PLATFORM_INFO_KEYS = ('/fw/upgradeprotocolversion', '/hw/platformtype', '/fw/t2serverversion', '/fw/fwversion')


def decode_unit_information(payload, *, response_profile,backend=None):
    """Decode the four strings returned by the unit-information request (1420)."""
    if response_profile not in ('revision', 'platform-service'):
        raise ValueError('Unknown unit information profile')
    from .control_backend import control_backend
    if control_backend(backend)=='rust':
        from .rust_control import transform,texts
        values=texts(transform(2,1420,payload,option=1 if response_profile=='revision' else 2,error=ProtocolError))
        return dict(zip(('serial','model','line','firmware'),values))
    reader = _Reader(payload)
    fields = {}
    for name, capacity in (('serial', 128), ('model', 64), ('line', 64), ('firmware', 128)):
        tag, enclosing, length = struct.unpack('>BII', reader.take(9))
        if tag != 0x14 or enclosing != length + 4 or length > 4096:
            raise ProtocolError(f'Invalid unit information string for {name}')
        raw = reader.take(length)
        if response_profile == 'platform-service':
            # The Windows consumer copies to fixed C buffers and sets their
            # final byte to NUL. Consume the entire wire field before trimming.
            raw = raw[:capacity-1].partition(b'\0')[0]
        try:
            fields[name] = raw.decode('ascii')
        except UnicodeDecodeError as error:
            raise ProtocolError(f'Non-ASCII unit information for {name}') from error
    reader.finish()
    return fields


def _platform_properties(payload):
    names = {key.encode('ascii'):key for key in PLATFORM_INFO_KEYS}
    properties = {}
    for line in payload.split(b'\n'):
        key, separator, value = line.removesuffix(b'\r').partition(b'=')
        if not separator or key not in names:
            continue
        name = names[key]
        if not value or b'\0' in value or name in properties:
            raise ProtocolError('Invalid or duplicate device property')
        try:
            properties[name] = value.decode('ascii')
        except UnicodeDecodeError as error:
            raise ProtocolError('Non-ASCII device information') from error
    return properties


def _revision_properties(payload):
    try:
        lines = payload.decode('ascii').splitlines()
    except UnicodeDecodeError as error:
        raise ProtocolError('Non-ASCII device information') from error
    properties = {}
    for line in lines:
        if not line:
            continue
        key, separator, value = line.partition('=')
        if not separator or '=' in value:
            raise ProtocolError('Malformed device property')
        if not key or not value or key in properties:
            raise ProtocolError('Empty or duplicate device property')
        properties[key] = value
    return properties


def parse_device_info(data, *, response_profile='revision',backend=None):
    """Parse a complete vendor-control response and validate the known profile."""
    if response_profile not in ('revision','platform-service'):
        raise ValueError('Unknown eye device-information response profile')
    if not isinstance(data, bytes):
        raise ProtocolError('Expected device-information response bytes')
    if not 24 <= len(data) <= 512:
        raise ProtocolError(f'Device-information transfer returned {len(data)} bytes; expected 24 to 512')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_usb import device_info
        return device_info(data,response_profile,error=ProtocolError)
    length = struct.unpack_from('<I',data,0x14)[0]
    if length > len(data)-24:
        raise ProtocolError(f'Device-information header declares {length} property bytes; received {len(data)-24}')
    payload = data[24:24+length]
    properties = _platform_properties(payload) if response_profile == 'platform-service' else _revision_properties(payload)
    # The platform startup gate compares the firmware record. T2 server
    # versions are reported separately; the revision profile pins its build.
    validate_device_info(properties, require_reference_server=response_profile == 'revision')
    return properties
