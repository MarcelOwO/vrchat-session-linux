"""Offline wearable payload decoder recovered from Tobii service 1.16.36.0.

No USB framing, gaze-field semantics or device I/O. Unknown field values are
skipped with the source's typed-container structure, within explicit bounds.
"""
from dataclasses import dataclass
import struct

class DecodeError(ValueError): pass

def skip_typed_value(take):
    """Skip one source-format value using a bounded, iterative traversal."""
    pending=[1]
    while pending:
        if not pending[-1]:
            pending.pop();continue
        pending[-1]-=1
        tag=take(1)[0]
        length=struct.unpack('>I',take(4))[0]
        if tag==5:
            if length!=4:raise DecodeError('Invalid skipped descriptor length')
            descriptor=struct.unpack('>I',take(4))[0]
            count=(descriptor>>16)&0xfff
            if count:
                if len(pending)>=64:raise DecodeError('Skipped value nesting exceeds decoder bound')
                pending.append(count)
        else:take(length)

def _f32(value):
    return struct.unpack('<f',struct.pack('<f',value))[0]

@dataclass(frozen=True)
class WearableField:
    field_id: int
    value: int | float | tuple[float,...]

_VEC3={2,4,8,10,18,20}
_SCALAR={6,7,12,13,29}
_VEC2_64={16,17}
_VEC2_32={23,25}

class _Reader:
    def __init__(self,data):
        self.data=memoryview(data)
        self.position=0

    def take(self,count):
        end=self.position+count
        if end>len(self.data):raise DecodeError('Truncated wearable payload')
        value=self.data[self.position:end]
        self.position=end
        return value

    def typed(self,tag,size):
        actual=self.take(1)[0]
        length=struct.unpack('>I',self.take(4))[0]
        if actual!=tag or length!=size:raise DecodeError('Unexpected wearable type or length')
        return self.take(size)

    def descriptor(self):
        return struct.unpack('>I',self.typed(5,4))[0]

    def fixed32(self):
        value=struct.unpack('>i',self.typed(3,4))[0]
        # Source CVTDQ2PS rounds BEFORE applying the exact power-of-two scale.
        return _f32(_f32(value)*2**-16)

    def fixed64(self):
        value=struct.unpack('>q',self.typed(4,8))[0]
        return float(value)*2**-42

    def vector(self,descriptor,count,wide=False):
        if self.descriptor()!=descriptor:raise DecodeError('Unexpected vector descriptor')
        reader=self.fixed64 if wide else self.fixed32
        return tuple(_f32(reader()) for _ in range(count))

    def skip_value(self):
        """Skip one typed value including descriptor-defined children.

        Source VA41ad90/41acf0 uses the high 12 descriptor bits as the child
        count. Bound nesting to avoid exhausting resources on malformed input.
        Descriptor lengths are required to be four even though the original
        skip routine does not check that length before reading four bytes.
        """
        skip_typed_value(self.take)

def decode_wearable_payload(data,*,backend=None):
    """Decode one complete payload at the original parse_wearable boundary.

    Limit to 256 fields/64KiB; reject trailing bytes. Unknown IDs are skipped.
    Numeric values have no asserted gaze units/coordinate meaning yet.
    """
    if not isinstance(data,(bytes,bytearray)) or len(data)>65536:
        raise DecodeError('Supply a bounded bytes payload')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import decode
        return decode(1,data)
    reader=_Reader(data)
    header=reader.descriptor()
    if header&0xffff!=0xbb8:raise DecodeError('Wrong wearable field-list descriptor')
    count=(header>>16)&0xfff
    if count>256:raise DecodeError('Wearable field count exceeds decoder bound')
    fields=[]
    for _ in range(count):
        if reader.descriptor()!=0x20bb9:raise DecodeError('Wrong field-ID descriptor')
        field_id=struct.unpack('>I',reader.typed(2,4))[0]
        if not 1<=field_id<=33:
            reader.skip_value();continue
        if field_id==1: value=struct.unpack('>Q',reader.typed(6,8))[0]
        elif field_id in _VEC3:value=reader.vector(0x31f42,3)
        elif field_id in _SCALAR:value=reader.fixed32()
        elif field_id in _VEC2_64:value=reader.vector(0x21f40,2,wide=True)
        elif field_id in _VEC2_32:value=reader.vector(0x21f43,2)
        else:value=struct.unpack('>I',reader.typed(2,4))[0]
        fields.append(WearableField(field_id,value))
    if reader.position!=len(data):raise DecodeError('Trailing wearable payload bytes')
    return tuple(fields)

def decode_wearable_packet(packet,*,backend=None):
    """Route an already framed, unsolicited wearable event (type S/opcode505).

    Framing/firmware profile must be selected separately; this function does
    not auto-detect USB lengths or claim a live supported device.
    """
    from .eye_capture import Packet
    if not isinstance(packet,Packet):raise TypeError('Supply an explicitly framed Packet')
    if packet.message_type!=0x53 or packet.opcode!=0x505:
        raise DecodeError('Not a supported unsolicited wearable event')
    return decode_wearable_payload(packet.payload,backend=backend)

# Source service converter VA642860; offsets are relative to its 208-byte
# callback record. These are not SRanipal ABI offsets or asserted gaze names.
_RECORD_OFFSETS={1:0,2:0x10,3:0x1c,4:0x20,5:0x2c,6:0x30,7:0x34,
    8:0x54,9:0x60,10:0x64,11:0x70,12:0x74,13:0x78,14:0xc,15:8,
    16:0x38,17:0x7c,18:0xb4,19:0xb0,20:0xa0,21:0x9c,22:0x40,
    23:0x44,24:0x84,25:0x88,26:0xc0,27:0xc4,28:0xc8,29:0xcc,
    30:0x4c,31:0x50,32:0x90,33:0x94}

def wearable_native_record(fields,*,backend=None):
    """Reproduce the source service's intermediate record, not an SDK frame."""
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import project
        return project(1,fields)
    record=bytearray(0xd0)
    for field in fields:
        if not isinstance(field,WearableField) or field.field_id not in _RECORD_OFFSETS:
            raise DecodeError('Unsupported wearable field record')
        identity,value=field.field_id,field.value
        offset=_RECORD_OFFSETS[identity]
        try:
            if identity==1:
                struct.pack_into('<Q',record,offset,value)
            elif identity in _VEC3:
                if not isinstance(value,tuple) or len(value)!=3:raise DecodeError('Expected vector3')
                struct.pack_into('<3f',record,offset,*value)
            elif identity in _VEC2_32|_VEC2_64:
                if not isinstance(value,tuple) or len(value)!=2:raise DecodeError('Expected vector2')
                struct.pack_into('<2f',record,offset,*value)
            elif identity in _SCALAR:
                struct.pack_into('<f',record,offset,value)
            else:
                struct.pack_into('<I',record,offset,value)
        except (struct.error,OverflowError,TypeError) as error:
            raise DecodeError('Wearable field value does not match its source type') from error
        if identity==18:struct.pack_into('<I',record,0xac,1)
        elif identity==20:struct.pack_into('<I',record,0x98,1)
    return bytes(record)

def wearable_callback_record(native_record, initial=None,*,backend=None):
    """Translate service callback VA61e3ec..61e6f4's 252-byte output stores.

    This is still a source intermediate, not SRanipal ABI. Optional initial
    bytes preserve the source's untouched unused array entries for verification.
    """
    if len(native_record)!=208:raise DecodeError('Expected 208-byte native record')
    if initial is not None and len(initial)!=252:raise DecodeError('Expected 252 initial bytes')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import callback
        return callback(1,native_record,initial)
    output=bytearray(initial) if initial is not None else bytearray(252)
    def integer(offset):return struct.unpack_from('<I',native_record,offset)[0]
    def scalar(offset):return struct.unpack_from('<f',native_record,offset)[0]
    def put_integer(offset,value):struct.pack_into('<I',output,offset,value)
    def copy(source,target,length=4):output[target:target+length]=native_record[source:source+length]
    copy(0,0,16)
    for src,dst in ((0x10,0x10),(0x54,0x58)):
        put_integer(dst,int(integer(src+12)!=0))
        copy(src,dst+4,12)
        put_integer(dst+16,int(integer(src+28)!=0))
        copy(src+16,dst+20,12)
        put_integer(dst+32,int(scalar(src+32)>=0))
        copy(src+32,dst+36)
        put_integer(dst+40,int(scalar(src+36)>=0))
        copy(src+36,dst+44)
        # Source tests the second component for this validity, not both.
        put_integer(dst+48,int(scalar(src+44)>=0))
        copy(src+40,dst+52,8)
        put_integer(dst+60,int(integer(src+48)!=0))
        for axis in (0,1):
            source = src + 52 + 4 * axis
            target = dst + 64 + 4 * axis
            value = scalar(source)
            if value < 0:
                put_integer(target, 0)
            elif value > 1:
                put_integer(target, 0x3f800000)
            else:
                # MOVSS stores the original bits on unordered comparisons.
                # Packing a Python float here may quiet a signaling NaN.
                copy(source, target)
    for src,dst in ((0x9c,0xa0),(0xb0,0xb0)):
        put_integer(dst,int(integer(src)!=0))
        copy(src+4,dst+4,12)
    put_integer(0xc0,int(integer(0xc8)!=0))
    copy(0xcc,0xc4)
    count=0
    if integer(0xc0):
        put_integer(0xc8,0)
        count=1
    put_integer(0xf4,count)
    if integer(0xc4):
        put_integer(0xc8+4*count,4)
        count+=1
        put_integer(0xf8,1)
    else:
        put_integer(0xf8,0)
    put_integer(0xf0,count)
    return bytes(output)
