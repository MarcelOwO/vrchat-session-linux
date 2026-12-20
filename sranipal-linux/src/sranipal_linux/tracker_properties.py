"""Decode the public USB tracker properties returned by opcode 1330."""
import struct
from .control_backend import control_backend

from .control_protocol import TRACKER_PROPERTIES_MIN_VERSION
from .tobii_commands import TobiiCommand
from .tobii_protocol import MAX_MESSAGE_BYTES, ServiceMessage, ServiceProtocolError


# Capacities of the USB consumer's C strings after its 119-byte wire record copy.
_STRING_FIELDS = {
    0: ('integration_type', 119),
    3: ('platform_type', 119),
    4: ('sub_platform_type', 119),
    8: ('lot_id', 64),
    9: ('integration_id', 64),
    10: ('calibration_version', 119),
    11: ('calibration_date', 119),
}
_BOOL_FIELDS = (1, 5, 7)
_FIELD = struct.Struct('>BIIBIIBII')
# The native dispatcher reserves the next 124-byte slot before testing for
# the end of input in its 12,000-byte per-tracker decoder arena.
_MAX_FIELDS = (0x2ee0 - 0x488 - 0x208) // 124 - 1


def tracker_properties_supported(version):
    return type(version) is int and version >= TRACKER_PROPERTIES_MIN_VERSION


def tracker_properties_query(message_id,*,backend=None):
    from .tobii_commands import _empty
    return _empty(1330,message_id,backend)


def decode_tracker_properties(message,*,backend=None):
    """Return present properties. Unknown field IDs are ignored by the USB consumer.

    Each wire record carries a field ID and a length-prefixed string. Windows
    interprets the bytes as a C string. Latin-1 preserves non-ASCII octets in
    the JSON representation without assigning a device-specific text encoding.
    """
    if not isinstance(message, ServiceMessage) or message.message_type != 0x52 or message.opcode != 1330:
        raise ServiceProtocolError('Expected tracker properties response')
    if message.status:
        raise ServiceProtocolError(f'Tracker properties query rejected with status {message.status}')
    result = {}
    for identity, value in tracker_text_fields(message.payload,backend=backend):
        if identity in _STRING_FIELDS:
            name, limit = _STRING_FIELDS[identity]
            result[name] = value[:limit]
        elif identity in _BOOL_FIELDS:
            if value not in ('true', 'false'):
                raise ServiceProtocolError(f'Invalid boolean tracker property {identity}')
            result[f'field_{identity}'] = value == 'true'
    return result


def tracker_text_fields(body,*,backend=None):
    """Read the shared native field records for USB properties (1330) and state (1490)."""
    if not isinstance(body, bytes) or len(body) > MAX_MESSAGE_BYTES - 26:
        raise ServiceProtocolError('Invalid tracker properties payload')
    if control_backend(backend)=='rust':
        from .rust_control import tracker_fields
        return tracker_fields(body,error=ServiceProtocolError)
    fields = []
    offset = 0
    while offset < len(body):
        if len(fields) >= _MAX_FIELDS:
            raise ServiceProtocolError('Too many tracker property fields')
        if len(body) - offset < _FIELD.size:
            raise ServiceProtocolError('Truncated tracker property field')
        tag, width, descriptor, scalar, size, identity, text, enclosing, length = _FIELD.unpack_from(body, offset)
        offset += _FIELD.size
        if (tag, width, descriptor, scalar, size, text) != (5, 4, 0x22710, 2, 4, 20):
            raise ServiceProtocolError('Invalid tracker property field types')
        if enclosing != length + 4 or length > len(body) - offset:
            raise ServiceProtocolError('Invalid tracker property string length')
        value = body[offset:offset + min(length, 119)].partition(b'\0')[0].decode('latin-1')
        offset += length
        fields.append((identity, value))
    return tuple(fields)
