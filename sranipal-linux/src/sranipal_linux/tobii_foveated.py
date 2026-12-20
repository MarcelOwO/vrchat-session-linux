"""Offline Tobii 0x509 wearable-foveated typed event decoder.

This reproduces the typed-field parser only.  Field meanings, downstream
callback conversion, subscription support and actual device data are unknown.
"""
import struct
from .tobii_wearable import DecodeError, WearableField, _Reader

def decode_foveated_payload(data,*,backend=None):
    if not isinstance(data,(bytes,bytearray)) or len(data)>65536:
        raise DecodeError('Supply a bounded bytes payload')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import decode
        return decode(2,data)
    reader=_Reader(data);header=reader.descriptor()
    if header&0xffff!=0xbb8:raise DecodeError('Wrong foveated field-list descriptor')
    count=(header>>16)&0xfff
    if count>256:raise DecodeError('Foveated field count exceeds decoder bound')
    fields=[]
    for _ in range(count):
        if reader.descriptor()!=0x20bb9:raise DecodeError('Wrong field-ID descriptor')
        field=struct.unpack('>I',reader.typed(2,4))[0]
        if field==1:value=struct.unpack('>Q',reader.typed(6,8))[0]
        elif field==2:value=struct.unpack('>I',reader.typed(2,4))[0]
        elif field in (3,4,5):value=reader.vector(0x31f42,3)
        elif field==6:value=reader.fixed32()
        else:
            reader.skip_value();continue
        fields.append(WearableField(field,value))
    if reader.position!=len(data):raise DecodeError('Trailing foveated payload bytes')
    return tuple(fields)

def decode_foveated_packet(packet,*,backend=None):
    """Decode a source opcode 0x509 event with its explicit stream identity."""
    from .eye_capture import Packet
    if not isinstance(packet,Packet):raise TypeError('Supply an explicitly framed Packet')
    if packet.message_type!=0x53 or packet.opcode!=0x509:
        raise DecodeError('Not a supported unsolicited foveated event')
    return decode_foveated_payload(packet.payload,backend=backend)

def foveated_native_record(fields,*,backend=None):
    """Build the original service's 56-byte foveated callback record.

    This is a service-internal intermediate, not an SRanipal gaze frame.
    Values outside 0..2 for field 2 leave its previous record value intact,
    as observed in the original field dispatch. Unknown decoded fields are
    skipped; the wire decoder likewise excludes unrecognized fields.
    """
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import project
        return project(2,fields)
    record=bytearray(56)
    for field in fields:
        if not isinstance(field,WearableField):raise DecodeError('Expected decoded foveated fields')
        identity,value=field.field_id,field.value
        try:
            if identity==1:struct.pack_into('<Q',record,0,value)
            elif identity==2:
                if type(value) is not int or not 0<=value<=0xffffffff:raise DecodeError('Expected unsigned field 2')
                if value<=2:struct.pack_into('<I',record,8,value)
            elif identity in (3,4,5):
                if not isinstance(value,tuple) or len(value)!=3:raise DecodeError('Expected foveated vector3')
                struct.pack_into('<3f',record,12+12*(identity-3),*value)
            elif identity==6:struct.pack_into('<f',record,48,value)
        except (struct.error,OverflowError,TypeError) as error:
            raise DecodeError('Foveated field value does not match source type') from error
    return bytes(record)
