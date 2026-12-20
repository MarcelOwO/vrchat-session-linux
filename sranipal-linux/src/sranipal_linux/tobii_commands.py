"""Recovered Tobii calibration command serializers, without device I/O.

Returns inner service messages. USB envelope framing is a separate layer.
Source platform service 1.16.36.0, builders VA40e7b0..40f190.
"""
from dataclasses import dataclass
import math
import struct
from .control_backend import control_backend
from . import rust_control as _rust

def _empty(opcode,identity,backend=None):
    return _rust.command(opcode,identity) if control_backend(backend)=='rust' else TobiiCommand(opcode,identity)

def _u32(value):
    if type(value) is not int or not 0<=value<=0xffffffff:
        raise ValueError('Expected uint32')
    return struct.pack('>I',value)

def _typed_uint(value):return b'\x02'+_u32(4)+_u32(value)

def stream_columns_query(message_id, wire_id,*,backend=None):
    from .stream_catalog import validate_column_stream
    validate_column_stream(wire_id)
    if control_backend(backend)=='rust':return _rust.command(1210,message_id,_rust.uint_args(wire_id))
    return TobiiCommand(1210, message_id, _typed_uint(wire_id))

def stream_types_query(message_id,*,backend=None):return _empty(1200,message_id,backend)
def unit_information(message_id,*,backend=None):return _empty(1420,message_id,backend)
def output_frequency_query(message_id,*,backend=None):return _empty(1610,message_id,backend)
def output_frequencies_query(message_id,*,backend=None):return _empty(1630,message_id,backend)
def advanced_output_frequency_query(message_id,*,backend=None):return _empty(1650,message_id,backend)
def advanced_output_frequencies_query(message_id,*,backend=None):return _empty(1670,message_id,backend)

def advanced_output_frequency_set(message_id,mode,hz,*,backend=None):
    if control_backend(backend)=='rust':return _rust.command(1660,message_id,_rust.uint_args(mode,hz))
    descriptor = b'\x05' + _u32(4) + _u32(0x22af8)
    return TobiiCommand(1660, message_id, descriptor + _typed_uint(mode) + _typed_uint(hz))

def enabled_eye_query(message_id,*,backend=None):return _empty(3170,message_id,backend)
def enabled_eye_set(message_id,value,*,backend=None):
    if type(value) is not int or value not in (1,2,3):raise ValueError('Expected tracker enabled-eye enum 1, 2 or 3')
    if control_backend(backend)=='rust':return _rust.command(3160,message_id,_rust.uint_args(value))
    return TobiiCommand(3160,message_id,_typed_uint(value))
def output_frequency_set(message_id,value,*,backend=None):
    """Explicit positive, representable Q16 request; device ranges unknown."""
    if isinstance(value,bool):raise ValueError('Frequency must be numeric')
    if control_backend(backend)=='rust':return _rust.command(1620,message_id,_rust.float_args((value,)))
    try:value=struct.unpack('<f',struct.pack('<f',value))[0]
    except (TypeError,OverflowError,struct.error) as error:raise ValueError('Invalid frequency') from error
    if not math.isfinite(value) or not 0<value<32768:raise ValueError('Frequency must fit positive signed Q16')
    encoded=math.trunc(value*65536)
    if encoded==0:raise ValueError('Frequency rounds to zero in Q16')
    return TobiiCommand(1620,message_id,b'\x03'+_u32(4)+struct.pack('>i',encoded))
def tracker_state_query(message_id,*,backend=None):
    """Build the original USB tracker state query; response handling is separate.

    Source VA 0x63e2b0 calls the VA 0x40f8f0 builder (opcode 1490).
    This serializer performs no device I/O and does not establish state freshness.
    """
    return _empty(1490,message_id,backend)
def feature_lock(message_id,feature_id=1001,*,backend=None):
    if control_backend(backend)=='rust':return _rust.command(1915,message_id,_rust.uint_args(feature_id))
    return TobiiCommand(1915,message_id,_typed_uint(feature_id))

EYE_STREAM_IDS = (0x505, 0x508, 0x509, 0x50b)

def stream_subscribe(message_id,stream_id,*,fields=(),backend=None):
    """Extended stream subscription, source VA410e00 (opcode 1220).

    Supports wearable (0x505), images (0x508/0x50b) and wearable foveated
    (0x509). The platform service selects 0x50b for limited eye images.
    An empty vector is sent unchanged; its device-side
    selection semantics and supported fields remain unverified.
    """
    if type(stream_id) is not int or stream_id not in EYE_STREAM_IDS:
        raise ValueError('Unsupported stream identifier')
    fields=tuple(fields)
    if len(fields)>256 or len(set(fields))!=len(fields):raise ValueError('Invalid stream field selection')
    if control_backend(backend)=='rust':return _rust.command(1220,message_id,_rust.uint_args(stream_id,len(fields),*fields))
    encoded=b''.join(_u32(field) for field in fields)
    vector=b'\x17'+_u32(4+len(encoded))+_u32(len(fields))+encoded
    return TobiiCommand(1220,message_id,_typed_uint(stream_id)+vector)

def stream_unsubscribe(message_id,stream_id,*,backend=None):
    """Extended stream unsubscription, source VA410ee0 (opcode 1230)."""
    if type(stream_id) is not int or stream_id not in EYE_STREAM_IDS:
        raise ValueError('Unsupported stream identifier')
    if control_backend(backend)=='rust':return _rust.command(1230,message_id,_rust.uint_args(stream_id))
    return TobiiCommand(1230,message_id,_typed_uint(stream_id))

def _coordinate(value):
    if isinstance(value,bool):raise ValueError('Coordinate must be numeric')
    try:value=struct.unpack('<f',struct.pack('<f',value))[0]
    except (TypeError,OverflowError,struct.error) as error:raise ValueError('Invalid coordinate') from error
    if not math.isfinite(value) or not -2**21<=value<2**21:
        raise ValueError('Coordinate exceeds signed Q42 range')
    return b'\x04'+_u32(8)+struct.pack('>q',math.trunc(value*2**42))

@dataclass(frozen=True)
class TobiiCommand:
    opcode: int
    message_id: int
    payload: bytes=b''

    def encode(self,*,backend=None):
        if type(self.message_id) is not int or not 1<=self.message_id<=0xffffffff:
            raise ValueError('Request ID must be a nonzero uint32')
        _u32(self.opcode)
        if not isinstance(self.payload,bytes) or len(self.payload)>1024*1024-26:
            raise ValueError('Invalid command payload')
        from .wire_backend import wire_backend
        if wire_backend(backend)=='rust':
            from .rust_wire import encode
            return encode((0x51,self.message_id,0,self.opcode,0),self.payload)
        payload=b'\0\0'+self.payload if self.payload else b''
        return struct.pack('>6I',0x51,self.message_id,0,self.opcode,0,len(payload))+payload

def calibration_start(message_id,*,backend=None):return _empty(1010,message_id,backend)
def calibration_stop(message_id,*,backend=None):return _empty(1020,message_id,backend)
def calibration_clear(message_id,*,backend=None):return _empty(1060,message_id,backend)
def calibration_retrieve(message_id,*,backend=None):return _empty(1100,message_id,backend)

def lens_configuration(message_id,first,second,*,backend=None):
    """Serialize the two source three-component lens vectors (opcode 1470).

    Vector meanings and units must be supplied by a validated device profile.
    """
    first,second=tuple(first),tuple(second)
    if len(first)!=3 or len(second)!=3:raise ValueError('Expected two three-component lens vectors')
    if control_backend(backend)=='rust':return _rust.command(1470,message_id,_rust.float_args(first+second))
    marker=b'\x05'+_u32(4)+_u32(0x31f41)
    return TobiiCommand(1470,message_id,marker+b''.join(map(_coordinate,first))+
                        marker+b''.join(map(_coordinate,second)))

def lens_vectors_from_ipd(value,*,backend=None):
    """Apply HTC's binary32 IPD-in-meters to lens-vector transform."""
    if isinstance(value,bool):raise ValueError('IPD must be numeric')
    if control_backend(backend)=='rust':
        values=_rust.numeric(1,(value,));return values[:3],values[3:]
    try:
        value=struct.unpack('<f',struct.pack('<f',value))[0]
        if not math.isfinite(value):raise ValueError('IPD must be finite')
        def component(number):
            half=struct.unpack('<f',struct.pack('<f',number/2.0))[0]
            return struct.unpack('<f',struct.pack('<f',half*1000.0))[0]
        left,right=component(value),component(-value)
    except (TypeError,OverflowError,struct.error) as error:raise ValueError('Invalid IPD') from error
    if not math.isfinite(left) or not math.isfinite(right):raise ValueError('IPD conversion overflow')
    return (left,0.0,0.0),(right,0.0,0.0)

def calibration_point_from_htc(point,*,backend=None):
    """Convert an HTC SDK 3D calibration point to device-side coordinates.

    EyeCameraModule performs binary32 negation of X and multiplication of all
    components by 1000 before forwarding the point. This does not validate
    that the target is physically visible to a particular headset.
    """
    try:
        values=tuple(point)
        if len(values)!=3 or any(isinstance(v,bool) for v in values):
            raise ValueError('Expected three numeric coordinates')
        if control_backend(backend)=='rust':return _rust.numeric(2,values)
        values=tuple(struct.unpack('<f',struct.pack('<f',v))[0] for v in values)
        if not all(math.isfinite(v) for v in values):raise ValueError('Coordinates must be finite')
        result=tuple(struct.unpack('<f',struct.pack('<f',v*1000.0))[0]
                     for v in (-values[0],values[1],values[2]))
    except (TypeError,OverflowError,struct.error) as error:
        raise ValueError('Invalid HTC calibration point') from error
    if not all(math.isfinite(v) for v in result):raise ValueError('Coordinate conversion overflow')
    return result

def calibration_apply(message_id,blob,*,backend=None):
    if not isinstance(blob,bytes) or not 1<=len(blob)<=1024*1024-35:
        raise ValueError('Supply a nonempty bounded calibration blob')
    if control_backend(backend)=='rust':return _rust.command(1110,message_id,blob)
    return TobiiCommand(1110,message_id,b'\x15'+_u32(len(blob)+4)+_u32(len(blob))+blob)
def calibration_compute(message_id,*,per_eye_results=False,backend=None):
    if type(per_eye_results) is not bool:raise ValueError('Supply a boolean per-eye result selector')
    return _empty(1071 if per_eye_results else 1070,message_id,backend)

def calibration_point(message_id,point,*,discard=False,eyes=3,per_eye_results=False,backend=None):
    """Source 2D/3D point commands; coordinates retain caller/source units."""
    point=tuple(point)
    if len(point) not in (2,3):raise ValueError('Calibration point must have 2 or 3 components')
    if type(discard) is not bool or type(eyes) is not int or eyes not in (1,2,3):
        raise ValueError('Supply discard boolean and source eye selector 1, 2 or 3')
    if type(per_eye_results) is not bool or (per_eye_results and (len(point) != 2 or discard)):
        raise ValueError('Per-eye collection results require a 2D collect request')
    opcode = 1032 if per_eye_results else (1080 if discard else 1030)+(len(point)-2)
    if control_backend(backend)=='rust':return _rust.command(opcode,message_id,_rust.float_args(point)+_rust.uint_args(eyes))
    return TobiiCommand(opcode,message_id,b''.join(_coordinate(x) for x in point)+_typed_uint(eyes))
