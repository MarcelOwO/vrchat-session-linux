"""Canonical byte bridge for Rust-owned Tobii control codecs."""
import ctypes as C
from functools import lru_cache
import struct
import threading
from .rust_library import default_library,load_library

_buffers=threading.local()
_ERRORS={10:'Truncated typed value',11:'Unexpected typed value or length',12:'Trailing control payload bytes',
         13:'Control payload exceeds bounds',14:'Unsupported control format',15:'Invalid control descriptor',
         16:'Invalid coordinate or conversion overflow',17:'Frequency must fit positive signed Q16',
         18:'Invalid control field or enum selection',19:'Invalid control text',20:'Non-ASCII control text',
         21:'Invalid boolean tracker state',22:'Unsupported challenge length',23:'Invalid control record size'}

@lru_cache(maxsize=4)
def _library(path):
    lib=load_library(path);fn=lib.srl_control_transform
    fn.argtypes=[C.c_uint32,C.c_uint32,C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)]
    fn.restype=C.c_int32;return lib

def library():return _library(str(default_library()))
def transform(action,kind,data=b'',*,option=0,error=ValueError):
    output=getattr(_buffers,'output',None);capacity=len(data)+4096
    if output is None or len(output)<capacity:output=_buffers.output=C.create_string_buffer(capacity)
    written=C.c_size_t()
    status=library().srl_control_transform(action,kind,option,C.c_char_p(data),len(data),output,len(output),C.byref(written))
    if status in _ERRORS:raise error(_ERRORS[status])
    if status:raise RuntimeError(f'Rust control transform failed: {status}')
    return C.string_at(output,written.value)

def command(opcode,identity,data=b''):
    from .tobii_commands import TobiiCommand
    return TobiiCommand(opcode,identity,transform(1,opcode,data))

def float_args(values):
    values=tuple(values)
    if any(isinstance(v,bool) for v in values):raise ValueError('Expected numeric values')
    try:return struct.pack('<'+'f'*len(values),*values)
    except (struct.error,OverflowError,TypeError) as error:raise ValueError('Invalid numeric argument') from error

def uint_args(*values):
    if any(type(v) is not int or not 0<=v<=0xffffffff for v in values):raise ValueError('Expected uint32')
    return struct.pack('<'+'I'*len(values),*values)

def numeric(kind,values):
    raw=transform(3,kind,float_args(values));return struct.unpack('<'+'f'*(len(raw)//4),raw)

def texts(raw,*,ids=False):
    position=0;values=[]
    count=struct.unpack_from('<I',raw)[0] if ids else 4
    if ids:position=4
    for _ in range(count):
        if ids:identity,=struct.unpack_from('<I',raw,position);position+=4
        n,=struct.unpack_from('<I',raw,position);position+=4
        value=raw[position:position+n].decode('latin-1');position+=n
        values.append((identity,value) if ids else value)
    if position!=len(raw):raise RuntimeError('Invalid native text result')
    return tuple(values)

def property_value(opcode,payload,*,error):
    raw=transform(2,opcode,payload,error=error)
    if opcode in (1610,1640,1680):return struct.unpack('<f',raw)[0]
    if opcode==3170:return struct.unpack('<I',raw)[0]
    if opcode==1650:return struct.unpack('<II',raw)
    if opcode in (1630,1670):
        count,=struct.unpack_from('<I',raw)
        return tuple(struct.unpack_from('<II',raw,4+i*8) for i in range(count)) if opcode==1670 else struct.unpack('<'+'f'*count,raw[4:])
    if opcode in (1200,1210):
        count,=struct.unpack_from('<I',raw);position=4;rows=[]
        for _ in range(count):
            identity,value,extra=struct.unpack_from('<III',raw,position);position+=12;strings=[]
            for _ in range(2):
                n,=struct.unpack_from('<I',raw,position);position+=4
                strings.append(raw[position:position+n].decode('latin-1'));position+=n
            row=dict(column_id=identity,value_1=value,value_2=extra) if opcode==1210 else dict(wire_id=identity,platform_type=extra,value=value)
            row.update(text_1=strings[0],text_2=strings[1]);rows.append(row)
        return tuple(rows)
    raise ValueError('Unsupported native property opcode')

def tracker_fields(payload,*,error):return texts(transform(2,1490,payload,error=error),ids=True)
def state_record(fields,initial,*,error):
    entries=[]
    for identity,value in fields:
        # Unknown fields are ignored by the source consumer without parsing.
        if identity not in (0,1,2,3,8) and not (len(initial)==48 and identity==7):continue
        if not isinstance(value,str):raise error('Invalid tracker value')
        try:raw=value.encode('latin-1')
        except UnicodeError as e:raise error('Invalid tracker value') from e
        entries.append(uint_args(identity,len(raw))+raw)
    data=uint_args(len(initial))+initial+uint_args(len(entries))+b''.join(entries)
    return transform(5,0,data,error=error)
