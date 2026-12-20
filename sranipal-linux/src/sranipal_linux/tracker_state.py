"""Restricted offline decoder for the tracker's opcode-1490 state response.

This does not prove that a response is fresh or authorize reconciliation.
"""
from dataclasses import dataclass
import struct
from .control_backend import control_backend
from .tobii_protocol import ServiceMessage, ServiceProtocolError

@dataclass(frozen=True)
class TrackerState:
    calibration_active: bool | None
    fields: tuple[tuple[int, str], ...]

@dataclass(frozen=True)
class TrackerStateObservations:
    power_save_active: bool | None
    device_paused: bool | None
    calibration_active: bool | None

def observations_from_tracker_record(record):
    """Read the named original getters' value/presence pairs.

    Absent flags become unknown; the original getters reject absent fields.
    Presence establishes representation, not physical-state freshness.
    """
    if not isinstance(record,bytes) or len(record)!=48:raise ValueError('Expected 48-byte tracker state')
    values=[]
    for offset in (0,16,32):
        value,present=struct.unpack_from('<II',record,offset)
        values.append(value==1 if present!=0 else None)
    return TrackerStateObservations(*values)

def decode_tracker_state(message,*,backend=None):
    if not isinstance(message,ServiceMessage) or message.message_type!=0x52 or message.opcode!=1490:
        raise ServiceProtocolError('Expected tracker state response')
    if message.status!=0:raise ServiceProtocolError('Tracker state request failed')
    from .tracker_properties import tracker_text_fields
    fields = tracker_text_fields(message.payload,backend=backend)
    active=None
    for identity,value in fields:
        if identity==8:
            if value not in ('true','false'):raise ServiceProtocolError('Invalid calibration state')
            active=value=='true'
    return TrackerState(active,fields)

def tracker_boolean_record(state,initial=None,*,backend=None):
    """Reproduce the original boolean value/presence slots (first 40 bytes).

    Fields 1, 3 and 8 have named getters; fields 0 and 2 remain unassigned. Numeric
    state field 7 and the surrounding transaction are outside this boundary.
    """
    if not isinstance(state,TrackerState):raise TypeError('Expected TrackerState')
    if initial is not None and (not isinstance(initial,bytes) or len(initial)!=40):
        raise ValueError('Expected 40 initial state bytes')
    if control_backend(backend)=='rust':
        from .rust_control import state_record
        return state_record(state.fields,initial if initial is not None else bytes(40),error=ServiceProtocolError)
    record=bytearray(40) if initial is None else bytearray(initial)
    offsets={0:8,1:0,2:24,3:16,8:32}
    for identity,value in state.fields:
        if identity not in offsets:continue
        if value not in ('true','false'):raise ServiceProtocolError('Invalid boolean tracker state')
        struct.pack_into('<II',record,offsets[identity],int(value=='true'),1)
    return bytes(record)

def parse_tracker_uint32(text,*,backend=None):
    """Source CRT unsigned-long conversion with base zero, ASCII boundary.

    The original ignores the end pointer and errno. Overflow yields UINT_MAX;
    a representable negative magnitude is negated modulo 2**32.
    """
    if not isinstance(text,str) or not text.isascii() or '\0' in text or len(text)>119:
        raise ServiceProtocolError('Expected bounded ASCII tracker number')
    if control_backend(backend)=='rust':
        from .rust_control import transform
        return struct.unpack('<I',transform(6,0,text.encode('ascii'),error=ServiceProtocolError))[0]
    text=text.lstrip(' \t\n\r\v\f');negative=text.startswith('-')
    if text.startswith(('+','-')):text=text[1:]
    base=10
    if text.startswith(('0x','0X')):base=16;text=text[2:]
    elif text.startswith('0'):base=8
    value=0;digits=0
    for char in text.lower():
        number=ord(char)-ord('0') if '0'<=char<='9' else ord(char)-ord('a')+10 if 'a'<=char<='f' else base
        if number>=base:break
        value=value*base+number;digits+=1
    if not digits:return 0
    if value>0xffffffff:return 0xffffffff
    return (-value if negative else value)&0xffffffff

def tracker_runtime_record(state,initial=None,*,backend=None):
    """Original 48-byte value/presence state, including numeric field 7."""
    if initial is not None and (not isinstance(initial,bytes) or len(initial)!=48):
        raise ValueError('Expected 48 initial state bytes')
    if control_backend(backend)=='rust':
        if not isinstance(state,TrackerState):raise TypeError('Expected TrackerState')
        from .rust_control import state_record
        return state_record(state.fields,initial if initial is not None else bytes(48),error=ServiceProtocolError)
    record=bytearray(initial) if initial is not None else bytearray(48)
    record[:40]=tracker_boolean_record(state,bytes(record[:40]),backend=backend)
    for identity,value in state.fields:
        if identity==7:struct.pack_into('<II',record,40,parse_tracker_uint32(value,backend=backend),1)
    return bytes(record)
