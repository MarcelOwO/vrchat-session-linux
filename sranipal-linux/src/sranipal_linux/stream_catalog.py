"""Tobii platform service stream-type and column enumeration (USB opcodes 1200/1210)."""
import struct

from .tobii_protocol import ServiceProtocolError

# Windows maps the USB ID at 0x415e38, then the internal selector at
# 0x63da96 before calling the stream-type receiver. An unrecognized wire ID produces type 0.
_PLATFORM_TYPES = {
    0x500: 1, 0x501: 2, 0x502: 3, 0x503: 17, 0x504: 4, 0x505: 5, 0x50a: 6,
    0x1770: 7, 0x506: 8, 0x50d: 9, 0x507: 10, 0x508: 12,
    0x509: 14, 0x50b: 15, 0x50c: 16,
}
# The USB tracker supplies a 0x2ee0-byte decoder arena. The context takes
# 0x488 bytes, the schema record 0x208, and each advertised entry 0x88.
_RECORD_SPACE = 0x2ee0 - 0x488 - 0x208


def validate_column_stream(wire_id):
    # Public stream type 17 (wire ID 0x503) and unknown types map to
    # selector zero in the USB column method's table at 0x63d604.
    if type(wire_id) is not int or _PLATFORM_TYPES.get(wire_id, 17) == 17:
        raise ValueError('Expected a stream wire ID with a Windows column selector')



def _field_text(reader):
    tag, enclosing, length = struct.unpack('>BII', reader.take(9))
    if tag != 0x14 or enclosing != 4 + length:
        raise ServiceProtocolError('Invalid stream type string')
    # The platform callback exposes two 64-byte, NUL-terminated byte arrays.
    raw = bytes(reader.take(length)[:63]).partition(b'\0')[0]
    return raw.decode('latin-1')


def decode_stream_catalog(reader, opcode):
    columns = opcode == 1210
    entry_descriptor = 0x51388 if columns else 0x41389
    entry_bytes = 0x8c if columns else 0x88
    descriptor = reader.descriptor()
    count = ((descriptor >> 16) & 0xfff) - 1
    if descriptor & 0xffff != 0x100 or not 0 <= count <= _RECORD_SPACE // entry_bytes:
        raise ServiceProtocolError('Invalid stream catalogue count')
    reader.typed(2, 4)
    entries = []
    for _ in range(count):
        if reader.descriptor() != entry_descriptor:
            raise ServiceProtocolError('Invalid stream catalogue record descriptor')
        identity, = struct.unpack('>I', reader.typed(2, 4))
        first = _field_text(reader)
        second = _field_text(reader)
        value, = struct.unpack('>I', reader.typed(2, 4))
        if columns:
            extra, = struct.unpack('>I', reader.typed(2, 4))
            row = dict(column_id=identity, value_1=value, value_2=extra)
        else:
            row = dict(wire_id=identity, platform_type=_PLATFORM_TYPES.get(identity, 0), value=value)
        row.update(text_1=first, text_2=second)
        entries.append(row)
    if reader.position != len(reader.data):
        raise ServiceProtocolError('Trailing bytes after stream catalogue')
    return tuple(entries)
