"""Linux eye capture format carrying the host clock offset used per event."""
import struct

from .tobii_protocol import MAX_MESSAGE_BYTES, decode_service_message

MAGIC = b'SREYET01'
_MAGIC_V2 = b'SREYET02'
_MAGIC_V3 = b'SREYET03'
# Indices are part of the on-disk format.
ASSOCIATIONS = ('htc-buffer', 'latest-image', 'matching-frame-id', 'wearable-only')
_RECORD = struct.Struct('<Iq')


def write_event(stream, message, offset):
    if offset is None and message.opcode == 0x505:
        raise ValueError('A timed wearable event requires its clock offset')
    body = message.encode()
    stream.write(_RECORD.pack(len(body), offset if offset is not None else 0) + body)


def write_header(stream, association, *, allow_partial=False):
    if type(allow_partial) is not bool:raise ValueError('Partial selection must be boolean')
    mode = bytes([ASSOCIATIONS.index(association)])
    if allow_partial:
        stream.write(_MAGIC_V3 + mode + b'\x01')
    else:
        stream.write(_MAGIC_V2 + mode)


def read_capture_options(stream):
    magic = stream.read(len(MAGIC))
    if magic == MAGIC:
        return None, False
    if magic not in (_MAGIC_V2, _MAGIC_V3):
        raise ValueError('Invalid timed eye capture header')
    mode = stream.read(1)
    if not mode or mode[0] >= len(ASSOCIATIONS):
        raise ValueError('Invalid timed eye capture association')
    partial = False
    if magic == _MAGIC_V3:
        flags = stream.read(1)
        if flags not in (b'\x00', b'\x01'):
            raise ValueError('Invalid timed eye capture measurement flags')
        partial = flags == b'\x01'
    return ASSOCIATIONS[mode[0]], partial


def read_header(stream):
    association, _ = read_capture_options(stream)
    return association


def read_event_records(stream):
    while header := stream.read(_RECORD.size):
        if len(header) != _RECORD.size:
            raise ValueError('Truncated timed eye record header')
        size, offset = _RECORD.unpack(header)
        if not 24 <= size <= MAX_MESSAGE_BYTES:
            raise ValueError('Invalid timed eye record size')
        body = stream.read(size)
        if len(body) != size:
            raise ValueError('Truncated timed eye event')
        message = decode_service_message(body)
        if (message.message_type != 0x53 or message.status
                or message.opcode not in (0x505, 0x508, 0x509, 0x50b)):
            raise ValueError('Unexpected message in timed eye capture')
        yield message, offset


def read_events(stream):
    """Read all events from a complete timed capture of any supported version."""
    read_header(stream)
    yield from read_event_records(stream)
