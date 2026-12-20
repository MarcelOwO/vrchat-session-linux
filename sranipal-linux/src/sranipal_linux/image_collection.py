"""Image fields mapped into the recovered 32-bit service callback structure.

Based on platform service VA641ed0..642170. Pointers are kept as a separate
bytes object instead of copying original 32-bit addresses into host memory.
"""
from dataclasses import dataclass
import struct
from .limited_image_event import ImageField,ImageFieldList,ImageRegion,ImageLed
from .tobii_wearable import DecodeError

@dataclass(frozen=True)
class ImageCollection:
    record: bytes
    blob: bytes

def image_collection_from_fields(fields,*,backend=None):
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import project
        raw=project(3,fields)
        return ImageCollection(raw[:0x5a8],raw[0x5a8:])
    fields=tuple(fields)
    if any(not isinstance(field,ImageField) for field in fields):raise TypeError('Expected parsed image fields')
    record=bytearray(0x5a8);blob=b''
    for field in fields:
        key,value=field.field_id,field.value
        try:
            if key==1:struct.pack_into('<Q',record,0,value)
            elif 2<=key<=7:struct.pack_into('<I',record,8+4*(key-2),value)
            elif 9<=key<=13:struct.pack_into('<I',record,0x18c+4*(key-9),value)
            elif key==8:
                if not isinstance(value,ImageFieldList) or len(value.items)>10:raise DecodeError('Too many image regions')
                struct.pack_into('<I',record,0x20,len(value.items))
                for i,item in enumerate(value.items):
                    if not isinstance(item,ImageRegion) or len(item.remaining)!=6:raise DecodeError('Invalid image region')
                    struct.pack_into('<Iff6I',record,0x24+i*36,item.first,item.x,item.y,*item.remaining)
            elif key==14:
                if not isinstance(value,ImageFieldList) or len(value.items)>64:raise DecodeError('Too many LED items')
                struct.pack_into('<I',record,0x1a0,len(value.items))
                for i,item in enumerate(value.items):
                    if not isinstance(item,ImageLed) or len(item.values)!=3:raise DecodeError('Invalid image LED')
                    struct.pack_into('<3If',record,0x1a4+i*16,*item.values,item.intensity)
            elif key==15:
                if not isinstance(value,bytes):raise DecodeError('Invalid image blob')
                blob=value;struct.pack_into('<I',record,0x5a4,len(blob))
            else:raise DecodeError('Unsupported image field')
        except (struct.error,OverflowError,TypeError) as error:raise DecodeError('Invalid image field value') from error
    return ImageCollection(bytes(record),blob)
