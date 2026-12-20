"""Narrow, source-checked image event field decoder.

The bundled 32-bit service dispatches both 0x508 and 0x50b to the same generic
image field parser. It does not infer eye side, dimensions, pixel layout,
or that one blob is a complete callback image.
"""
from dataclasses import dataclass
import struct
from .tobii_wearable import DecodeError,skip_typed_value

@dataclass(frozen=True)
class ImageField:
    field_id: int
    value: object

@dataclass(frozen=True)
class ImageRegion:
    first: int
    x: float
    y: float
    remaining: tuple[int,...]

@dataclass(frozen=True)
class ImageLed:
    values: tuple[int,int,int]
    intensity: float

@dataclass(frozen=True)
class ImageFieldList:
    metadata: int
    items: tuple[ImageRegion | ImageLed,...]

def decode_limited_image_fields(payload,*,backend=None):
    if not isinstance(payload,bytes) or len(payload)>262144:raise DecodeError('Invalid bounded image payload')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import decode
        return decode(3,payload)
    position=0
    def take(n):
        nonlocal position
        if n<0 or position+n>len(payload):raise DecodeError('Truncated image payload')
        result=payload[position:position+n];position+=n;return result
    def typed(tag,size):
        marker,length=struct.unpack('>BI',take(5))
        if marker!=tag or length!=size:raise DecodeError('Unexpected image field type or length')
        return take(size)
    def uint(tag=2):return struct.unpack('>I',typed(tag,4))[0]
    def fixed32():
        value=struct.unpack('>i',typed(3,4))[0]
        rounded=struct.unpack('<f',struct.pack('<f',value))[0]
        return struct.unpack('<f',struct.pack('<f',rounded*2**-16))[0]
    def field_list(identity):
        descriptor=uint(5)
        count=(descriptor>>16)&0xfff
        if descriptor&0xffff!=0x100 or count<1 or count>65:
            raise DecodeError('Invalid image field list descriptor')
        metadata=uint();items=[]
        for _ in range(count-1):
            if identity==8:
                if uint(5)!=0x932c8:raise DecodeError('Invalid image region descriptor')
                first=uint();x=fixed32();y=fixed32()
                items.append(ImageRegion(first,x,y,tuple(uint() for _ in range(6))))
            else:
                if uint(5)!=0x42ee0:raise DecodeError('Invalid image LED descriptor')
                items.append(ImageLed(tuple(uint() for _ in range(3)),fixed32()))
        return ImageFieldList(metadata,tuple(items))
    header=uint(5)
    if header&0xffff!=0xbb8:raise DecodeError('Invalid image field-list descriptor')
    count=(header>>16)&0xfff
    if count>256:raise DecodeError('Image field count exceeds decoder bound')
    fields=[]
    for _ in range(count):
        if uint(5)!=0x20bb9:raise DecodeError('Invalid image field descriptor')
        identity=uint()
        if not 1<=identity<=15:
            skip_typed_value(take);continue
        if identity==1:value=struct.unpack('>Q',typed(6,8))[0]
        elif identity in (2,3,4,5,6,7,9,10,11,12,13):value=uint()
        elif identity in (8,14):value=field_list(identity)
        elif identity==15:
            marker,enclosing=struct.unpack('>BI',take(5))
            size=struct.unpack('>I',take(4))[0]
            if marker!=0x15 or enclosing!=size+4 or size>262144:raise DecodeError('Invalid image blob')
            value=take(size)
        fields.append(ImageField(identity,value))
    if position!=len(payload):raise DecodeError('Trailing image field data')
    return tuple(fields)
