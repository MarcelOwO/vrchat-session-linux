"""Recovered USB tracker property responses, without device I/O.

Output frequency is copied from a Q16 float. Enabled-eye is the original
tracker enum 1/2/3; its left/right labels are not assigned here.
"""
import struct
from .advanced_frequency import frequency_hz
from .control_backend import control_backend
from .tobii_protocol import ServiceMessage,ServiceProtocolError
from .tobii_wearable import _Reader,_f32,DecodeError

PROPERTY_OPCODES={'tracker_properties':1330,'stream_types':1200,'stream_columns':1210,'output_frequency':1610,'output_frequencies':1630,'advanced_output_frequency':1650,
                  'advanced_output_frequencies':1670,'enabled_eye':3170}

def _frequency_pair(reader):
    if reader.descriptor() != 0x22af8:
        raise ServiceProtocolError('Invalid advanced frequency descriptor')
    mode = struct.unpack('>I', reader.typed(2, 4))[0]
    hz = struct.unpack('>I', reader.typed(2, 4))[0]
    return mode, hz

def select_advanced_frequency(pairs, hz):
    """The tracker setter takes the first matching rate and rejects mode zero."""
    for mode, advertised_hz in pairs:
        if advertised_hz == hz:
            if mode:
                return mode
            break
    raise ValueError('Requested rate has no selectable advertised mode')

def inspect_advanced_frequencies(message, hz, *, backend=None):
    """Return the number of advertised rates and the first selectable mode for Hz."""
    if (not isinstance(message, ServiceMessage) or message.message_type != 0x52
            or message.opcode != 1670 or message.status or not isinstance(message.payload, bytes)):
        raise ServiceProtocolError('Expected a successful advanced frequency advertisement')
    hz = frequency_hz(hz)
    selected = control_backend(backend)
    if selected == 'rust':
        from .rust_control import transform
        if not 18 <= len(message.payload) <= 18 + 4094 * 27:
            raise ServiceProtocolError('Invalid advanced frequency advertisement size')
        raw = transform(7, 1670, message.payload, option=hz, error=ServiceProtocolError)
        count, mode = struct.unpack('<II', raw)
        return count, mode or None
    pairs = decode_device_property(message, backend=selected)
    try:
        mode = select_advanced_frequency(pairs, hz)
    except ValueError:
        mode = None
    return len(pairs), mode

def decode_output_frequency_notification(payload, *, opcode=1640,backend=None):
    """Recover the gaze-rate callback float from either USB notification."""
    if not isinstance(payload,bytes):raise ServiceProtocolError('Invalid frequency notification')
    if control_backend(backend)=='rust':
        if opcode not in (1640,1680):raise ServiceProtocolError('Invalid frequency notification format')
        from .rust_control import property_value
        return property_value(opcode,payload,error=ServiceProtocolError)
    reader=_Reader(payload)
    if opcode==1640 and len(payload)==9:
        return reader.fixed32()
    if opcode==1680 and len(payload)==27:
        return _f32(_frequency_pair(reader)[1])
    raise ServiceProtocolError('Invalid frequency notification format')

def decode_device_property(message,*,backend=None):
    if not isinstance(message,ServiceMessage) or message.message_type!=0x52 or message.status!=0:
        raise ServiceProtocolError('Expected successful property response')
    if message.opcode not in PROPERTY_OPCODES.values():raise ServiceProtocolError('Unsupported property response')
    if message.opcode == 1330:
        from .tracker_properties import decode_tracker_properties
        return decode_tracker_properties(message,backend=backend)
    limit = 18 + 4094 * 27 if message.opcode == 1670 else 65536
    if message.opcode in (1200, 1210):
        from .tobii_protocol import MAX_MESSAGE_BYTES
        limit = MAX_MESSAGE_BYTES - 26
    if not isinstance(message.payload,bytes) or not 9<=len(message.payload)<=limit:raise ServiceProtocolError('Invalid property payload length')
    if control_backend(backend)=='rust':
        from .rust_control import property_value
        return property_value(message.opcode,message.payload,error=ServiceProtocolError)
    reader=_Reader(message.payload)
    try:
        if message.opcode in (1200, 1210):
            from .stream_catalog import decode_stream_catalog
            return decode_stream_catalog(reader, message.opcode)
        if message.opcode == 1650:
            if len(message.payload) != 27:
                raise ServiceProtocolError('Invalid advanced frequency size')
            return _frequency_pair(reader)
        if message.opcode == 1670:
            descriptor = reader.descriptor()
            count = ((descriptor >> 16) & 0xfff) - 1
            if descriptor & 0xffff != 0x100 or count < 0 or len(message.payload) != 18 + 27 * count:
                raise ServiceProtocolError('Invalid advanced frequency list')
            reader.typed(2, 4)
            return tuple(_frequency_pair(reader) for _ in range(count))
        if message.opcode==1630:
            tag,length,count=struct.unpack('>BII',reader.take(9))
            if tag!=0x18 or length!=4+count*4 or len(message.payload)!=9+count*4:
                raise ServiceProtocolError('Invalid frequency enumeration')
            # Original schema-6 parser consumes every element but stores ten.
            kept=min(count,10)
            values=tuple(_f32(_f32(struct.unpack('>i',reader.take(4))[0])*2**-16) for _ in range(kept))
            reader.take((count-kept)*4)
            return values
        if len(message.payload)!=9:raise ServiceProtocolError('Invalid scalar property length')
        if message.opcode==1610:return reader.fixed32()
        value=struct.unpack('>I',reader.typed(2,4))[0]
        return value if value in (1,2) else 3
    except DecodeError as error:raise ServiceProtocolError(str(error)) from error
