"""Stateless native event/record bridge; wire parsing and projection live in Rust.

The canonical field encoding is a migration boundary, not the USB protocol.
Python retains its public dataclasses and validates manually constructed values.
"""
import ctypes as C
from functools import lru_cache
import struct
import threading
from .rust_library import default_library,load_library
from .tobii_wearable import DecodeError,WearableField,_VEC3,_SCALAR,_VEC2_32,_VEC2_64

_buffers=threading.local()
_ERRORS={
    10:'Unknown field',
    11:'Truncated typed payload',
    12:'Unexpected type or length',
    13:'Unexpected descriptor',
    14:'Invalid skipped descriptor length',
    15:'Typed nesting exceeds bound',
    16:'Invalid image list descriptor',
    17:'Invalid image blob',
    18:'Payload exceeds decoder bound',
    19:'Invalid field list',
    20:'Trailing payload bytes',
    21:'Too many fields',
    22:'Field too large',
    23:'Invalid canonical list size',
    24:'Invalid canonical field size',
    25:'Trailing canonical fields',
    26:'Field value does not match source type',
    27:'Unknown wearable field',
    28:'Expected enum integer',
    29:'Too many image regions',
    30:'Too many image LEDs',
    31:'Blob exceeds source length',
    32:'Invalid image field',
    33:'Expected a supported 200x200 eye region with 8-bit pixels and valid stride',
    34:'Image region exceeds source buffer (integer overflow)',
    35:'Image region exceeds source buffer',
    36:'Incomplete limited-image profile',
    37:'Limited image has no region',
    38:'Invalid callback record size',
    39:'Invalid transform',
}


@lru_cache(maxsize=4)
def _library(path):
    lib=load_library(path)
    fn=lib.srl_payload_transform
    fn.argtypes=[C.c_uint32,C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)]
    fn.restype=C.c_int32
    return lib

def library():return _library(str(default_library()))

def transform(action,kind,data):
    capacity=max(10016,len(data)+2048)
    output=getattr(_buffers,'output',None)
    if output is None or len(output)<capacity:
        output=_buffers.output=C.create_string_buffer(capacity)
    written=C.c_size_t()
    status=library().srl_payload_transform(action,kind,C.c_char_p(data),len(data),output,len(output),C.byref(written))
    if status in _ERRORS:raise DecodeError(_ERRORS[status])
    if status:raise RuntimeError(f'Rust payload transform failed: {status}')
    return C.string_at(output,written.value)

def _format(kind,identity):
    if identity==1:return '<Q'
    if kind==1:
        if identity in _VEC3:return '<3f'
        if identity in _SCALAR:return '<f'
        if identity in _VEC2_32|_VEC2_64:return '<2f'
    elif kind==2:
        if identity in (3,4,5):return '<3f'
        if identity==6:return '<f'
    return '<I'

def decode(kind,data):
    from .limited_image_event import ImageField,ImageFieldList,ImageRegion,ImageLed
    raw=transform(1,kind,bytes(data));count,=struct.unpack_from('<I',raw);position=4;fields=[]
    for _ in range(count):
        identity,size=struct.unpack_from('<II',raw,position);position+=8
        value=raw[position:position+size];position+=size
        if kind==3 and identity in (8,14):
            metadata,n=struct.unpack_from('<II',value);items=[]
            fmt='<Iff6I' if identity==8 else '<3If';width=struct.calcsize(fmt)
            for i in range(n):
                values=struct.unpack_from(fmt,value,8+i*width)
                items.append(ImageRegion(*values[:3],values[3:]) if identity==8 else ImageLed(values[:3],values[3]))
            value=ImageFieldList(metadata,tuple(items))
        elif kind==3 and identity==15:pass
        else:
            values=struct.unpack(_format(kind,identity),value)
            value=values if len(values)>1 else values[0]
        fields.append((ImageField if kind==3 else WearableField)(identity,value))
    if position!=len(raw):raise RuntimeError('Invalid native field output')
    return tuple(fields)

def pack_fields(kind,fields):
    from .limited_image_event import ImageField,ImageFieldList,ImageRegion,ImageLed
    fields=tuple(fields);entries=[]
    if kind==3 and any(not isinstance(f,ImageField) for f in fields):raise TypeError('Expected parsed image fields')
    for field in fields:
        if kind!=3 and not isinstance(field,WearableField):raise DecodeError('Expected decoded wearable/foveated fields')
        identity,value=field.field_id,field.value
        if kind==2 and identity not in range(1,7):continue
        if kind==1 and identity not in range(1,34):raise DecodeError('Unsupported wearable field record')
        try:
            if kind==3 and identity in (8,14):
                if not isinstance(value,ImageFieldList) or len(value.items)>(10 if identity==8 else 64):
                    raise DecodeError('Invalid image list')
                # Metadata is ignored by the source collection converter.
                raw=struct.pack('<II',0,len(value.items))
                for item in value.items:
                    if identity==8:
                        if not isinstance(item,ImageRegion) or len(item.remaining)!=6:raise DecodeError('Invalid image region')
                        raw+=struct.pack('<Iff6I',item.first,item.x,item.y,*item.remaining)
                    else:
                        if not isinstance(item,ImageLed) or len(item.values)!=3:raise DecodeError('Invalid image LED')
                        raw+=struct.pack('<3If',*item.values,item.intensity)
            elif kind==3 and identity==15:
                if not isinstance(value,bytes):raise DecodeError('Invalid image blob')
                raw=value
            else:
                if kind==3 and identity not in range(1,16):raise DecodeError('Unsupported image field')
                fmt=_format(kind,identity)
                if kind==2 and identity==2 and (type(value) is not int or not 0<=value<=0xffffffff):
                    raise DecodeError('Expected unsigned field 2')
                if fmt in ('<2f','<3f'):
                    if not isinstance(value,tuple) or len(value)!=int(fmt[1]):raise DecodeError('Invalid vector')
                    raw=struct.pack(fmt,*value)
                else:raw=struct.pack(fmt,value)
            entries.append(struct.pack('<II',identity,len(raw))+raw)
        except (struct.error,OverflowError,TypeError) as error:raise DecodeError('Invalid source field value') from error
    return struct.pack('<I',len(entries))+b''.join(entries)

def project(kind,fields):return transform(2,kind,pack_fields(kind,fields))
def callback(kind,native,initial):return transform(3,kind,bytes(native)+(bytes(initial) if initial is not None else b''))

def sample(data,region,bits):
    try:header=struct.pack('<6Q',region.eye_id,region.width,region.height,region.stride,region.offset,bits)
    except (struct.error,OverflowError) as error:raise DecodeError('Image region exceeds source buffer') from error
    return transform(4,3,header+data)

def limited_image(fields):
    from .limited_image_conversion import LimitedImage
    raw=transform(5,3,pack_fields(3,fields))
    return LimitedImage(*struct.unpack_from('<IIQ',raw),raw[16:])
