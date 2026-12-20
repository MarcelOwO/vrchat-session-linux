"""Recovered HTC conversion from a Tobii per-eye record to SRanipal fields.

Source supplied EyeCameraDevice.dll, VA7bc0..7dc0. No coordinate conversion
or missing-value substitution is introduced. Transport/calibration are separate.
"""
import struct
from dataclasses import dataclass
from .frames import SingleEye,Verbose
from .wearable_clock import WearableClockMetadata
from .tracking_numerics import tracking_numeric_backend

def engine_eye_from_service(record,initial=None,*,backend=None):
    """Translate one 72-byte eye block using the 64-bit engine helper.

    The original writes boolean bytes and leaves their padding untouched.
    Starting from zero is an explicit host policy, not pooled-buffer evidence.
    """
    if len(record)!=72:raise ValueError('Expected a 72-byte service eye block')
    if initial is not None and len(initial)!=72:raise ValueError('Expected 72 initial bytes')
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import convert
        return convert(1,record,initial)
    output=bytearray(initial) if initial is not None else bytearray(72)
    for offset in (0,0x10,0x20,0x28,0x30,0x3c):
        output[offset]=int(struct.unpack_from('<I',record,offset)[0]==1)
    for offset,length in ((4,12),(0x14,12),(0x24,4),(0x2c,4),(0x34,8),(0x40,8)):
        output[offset:offset+length]=record[offset:offset+length]
    return bytes(output)

def engine_wearable_from_service(record,initial=None,*,backend=None):
    """Translate the numeric stream-engine wearable callback into 248 bytes.

    This is its internal queued message payload, not yet an HTC callback ABI.
    Caller supplies a previous buffer to preserve padding and untouched slots.
    """
    if len(record)!=252:raise ValueError('Expected a 252-byte service callback')
    if initial is not None and len(initial)!=248:raise ValueError('Expected 248 initial bytes')
    count=struct.unpack_from('<I',record,0xf0)[0]
    if count>10:raise ValueError('Source rejects more than ten improvements')
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import convert
        return convert(2,record,initial)
    output=bytearray(initial) if initial is not None else bytearray(248)
    output[:16]=record[:16]
    for start in (0x10,0x58):
        output[start:start+72]=engine_eye_from_service(record[start:start+72],output[start:start+72],backend='python')
    for flag in (0xa0,0xb0):output[flag]=int(struct.unpack_from('<I',record,flag)[0]==1)
    for offset in (0xa4,0xa8,0xac,0xb4,0xb8,0xbc):output[offset:offset+4]=record[offset:offset+4]
    struct.pack_into('<I',output,0xe8,count)
    for index in range(count):
        value=struct.unpack_from('<I',record,0xc8+index*4)[0]
        struct.pack_into('<I',output,0xc0+index*4,value+1 if value<=4 else 0)
    output[0xec]=int(struct.unpack_from('<I',record,0xc0)[0]==1)
    output[0xf0:0xf4]=record[0xc4:0xc8]
    output[0xf4]=int(struct.unpack_from('<I',record,0xf4)[0]==1)
    output[0xf5]=int(struct.unpack_from('<I',record,0xf8)[0]==1)
    return bytes(output)

def htc_callback_from_engine(record,*,clock_offset,initial=None,backend=None):
    """Expand the 248-byte engine payload into its 260-byte HTC callback view.

    The original callback writer preserves unused improvement slots. Zeroed
    initial memory is our policy; supply an initial buffer to reproduce that
    source behavior. Device clock and event timing remain separate concerns.
    """
    if len(record)!=248:raise ValueError('Expected a 248-byte engine wearable payload')
    if initial is not None and len(initial)!=260:raise ValueError('Expected 260 initial bytes')
    if type(clock_offset) is not int or not -(1<<63)<=clock_offset<(1<<63):raise ValueError('Expected signed 64-bit clock offset')
    count=struct.unpack_from('<I',record,0xe8)[0]
    if count>10:raise ValueError('Invalid improvement count')
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import convert
        return convert(3,record,initial,offset=clock_offset)
    out=bytearray(initial) if initial is not None else bytearray(260)
    timestamp=struct.unpack_from('<Q',record,0)[0]
    struct.pack_into('<QQ',out,0,timestamp,(timestamp+clock_offset)&0xffffffffffffffff)
    out[0x10:0x18]=record[8:16]
    for source,target in ((0x10,0x18),(0x58,0x60)):
        for offset in (0,0x10,0x20,0x28,0x30,0x3c):
            struct.pack_into('<I',out,target+offset,int(record[source+offset]!=0))
        for offset,length in ((4,12),(0x14,12),(0x24,4),(0x2c,4),(0x34,8),(0x40,8)):
            out[target+offset:target+offset+length]=record[source+offset:source+offset+length]
    for source,target in ((0xa0,0xa8),(0xb0,0xb8)):
        struct.pack_into('<I',out,target,int(record[source]!=0))
        out[target+4:target+16]=record[source+4:source+16]
    struct.pack_into('<I',out,0xd0,count)
    for index in range(count):
        value=struct.unpack_from('<I',record,0xc0+4*index)[0]
        if 1<=value<=5:struct.pack_into('<I',out,0xd4+4*index,value-1)
    for source,target in ((0xec,0xc8),(0xf4,0xfc),(0xf5,0x100)):
        struct.pack_into('<I',out,target,int(record[source]!=0))
    out[0xcc:0xd0]=record[0xf0:0xf4]
    return bytes(out)

def verbose_from_htc_callback(record,initial=None,*,backend=None):
    """Translate HTC's 64-bit 252-byte callback view, VA7dd0..7f26.

    This is a distinct layout from the 32-bit platform callback record.
    The source clears combined pupil/openness/position validity but leaves
    their values and convergence fields untouched. Zero initialization is
    our default; callers can supply an existing output to match the source.
    """
    if len(record)!=252:raise ValueError('Expected HTC 64-bit callback view (252 bytes)')
    if initial is not None and not isinstance(initial,Verbose):raise TypeError('Expected Verbose initial output')
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import convert
        return Verbose.from_buffer_copy(convert(5,record,bytes(initial) if initial is not None else None))
    output=bytearray(bytes(initial)) if initial is not None else bytearray(200)
    for source,target in ((0x18,0),(0x60,0x30)):
        output[target:target+48]=bytes(single_eye_from_wearable(
            record[source:source+72],SingleEye.from_buffer_copy(output[target:target+48]),backend='python'))
    validity=struct.unpack_from('<Q',output,0x60)[0]&~31
    for bit,source in enumerate((0xa8,0xb8)):
        if struct.unpack_from('<I',record,source)[0]==1:validity|=1<<bit
    struct.pack_into('<Q',output,0x60,validity)
    for source,target,length in ((0xac,0x68,12),(0xbc,0x74,12),(0xd0,0x98,4),(0xd4,0x9c,40)):
        output[target:target+length]=record[source:source+length]
    return Verbose.from_buffer_copy(output)

def single_eye_from_wearable(record, initial=None, *, backend=None):
    """Project a 72-byte per-eye wearable record into a 48-byte SingleEye.

    Source considers flags valid only when exactly 1 and preserves validity
    bits above bit 4 from the caller's initial output.
    """
    if len(record)!=72:raise ValueError('Expected a 72-byte per-eye wearable record')
    if initial is not None and not isinstance(initial,SingleEye):
        raise TypeError('Initial output must be SingleEye')
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import convert
        return SingleEye.from_buffer_copy(convert(4,record,bytes(initial) if initial is not None else None))
    output=bytearray(bytes(initial)) if initial is not None else bytearray(48)
    validity=struct.unpack_from('<Q',output,0)[0]&~31
    for bit,offset in enumerate((0,0x10,0x20,0x28,0x30)):
        if struct.unpack_from('<I',record,offset)[0]==1:
            validity|=1<<bit
    struct.pack_into('<Q',output,0,validity)
    for source,target,length in ((4,8,12),(0x14,0x14,12),(0x24,0x20,4),
                                  (0x2c,0x24,4),(0x34,0x28,8)):
        output[target:target+length]=record[source:source+length]
    return SingleEye.from_buffer_copy(output)

@dataclass(frozen=True)
class EyeMeasurementSample:
    """Immutable measured per-eye bytes; source clock units remain unresolved."""
    source_timestamp: int
    left_bytes: bytes
    right_bytes: bytes

    @property
    def left(self):return SingleEye.from_buffer_copy(self.left_bytes)

    @property
    def right(self):return SingleEye.from_buffer_copy(self.right_bytes)

@dataclass(frozen=True)
class WearableConvergence:
    """Tobii callback convergence; units/device behavior remain unverified."""
    valid: bool
    value: float
    source_timestamp: int

@dataclass(frozen=True)
class WearableVerboseSample:
    source_timestamp: int
    verbose_bytes: bytes
    convergence: WearableConvergence | None = None

    @property
    def verbose(self):return Verbose.from_buffer_copy(self.verbose_bytes)

def verbose_from_wearable(fields,*,allow_partial=False,backend=None,payload_backend=None):
    """Compose recovered 32-bit callback values into the 64-bit HTC view.

    Compose independently source-checked numeric conversions. Their runtime
    scheduling and real transport boundary remain unverified. It requires
    every field needed for named values; clock mapping stays separate.
    HTC's conversion does not fill convergence, so it remains invalid.
    """
    from .tobii_wearable import wearable_native_record,wearable_callback_record,DecodeError
    fields=tuple(fields)
    required={1,2,3,4,5,6,7,8,9,10,11,12,13,16,17,18,19,20,21,26,27}
    if type(allow_partial) is not bool:raise ValueError('Partial selection must be boolean')
    ids=[field.field_id for field in fields]
    present=set(ids)
    if (not allow_partial and not required.issubset(present)) or 1 not in present:
        raise DecodeError('Incomplete verbose measurement fields')
    from .wire_backend import wire_backend
    payload_backend=wire_backend(payload_backend)
    callback=wearable_callback_record(wearable_native_record(fields,backend=payload_backend),backend=payload_backend)
    backend=tracking_numeric_backend(backend)
    if backend == 'rust':
        from .rust_tracking import convert
        converted=convert(6,callback)
        adapted,verbose=converted[:260],Verbose.from_buffer_copy(converted[260:])
    else:
        adapted=htc_callback_from_engine(engine_wearable_from_service(callback,backend=backend),clock_offset=0,backend=backend)
        verbose=verbose_from_htc_callback(adapted[:252],backend=backend)
    timestamp=struct.unpack_from('<Q',callback,0)[0]
    convergence=(WearableConvergence(bool(struct.unpack_from('<I',adapted,0xc8)[0]),
                    struct.unpack_from('<f',adapted,0xcc)[0],timestamp) if {28,29}.issubset(ids) else None)
    if allow_partial:
        # Missing source fields may be zero-filled by the original intermediate
        # converter. Do not expose those zeros as measured, valid SDK values.
        for eye,requirements in ((verbose.left,((2,3),(4,5),(6,),(7,),(16,))),
                                 (verbose.right,((8,9),(10,11),(12,),(13,),(17,)))):
            for bit,group in enumerate(requirements):
                if not set(group).issubset(present):eye.validity &= ~(1<<bit)
        for bit,group in enumerate(((20,21),(18,19))):
            if not set(group).issubset(present):verbose.combined.eye.validity &= ~(1<<bit)
    return WearableVerboseSample(timestamp,bytes(verbose),convergence)

@dataclass(frozen=True)
class HtcCallbackSample:
    """Source camera callback metadata, not a host-clock timestamp."""
    source_frame: int
    source_timestamp_div1000: int
    verbose_bytes: bytes
    convergence: WearableConvergence | None = None
    # None denotes the original complete/unknown-provenance path. Partial
    # adapters retain explicit field presence independently of validity bits.
    source_fields: frozenset[int] | None = None
    clock_metadata: WearableClockMetadata | None = None

    @property
    def verbose(self):return Verbose.from_buffer_copy(self.verbose_bytes)

def sample_from_htc_callback(record,initial=None,*,backend=None):
    """HTC VA7f66..7fa1 reads uint32 +10 and divides uint32 +8 by 1000.

    Preserve its low-32-bit timestamp behavior exactly. This does not assert
    that the platform's separate 64-bit timestamp has the same epoch/units.
    """
    backend=tracking_numeric_backend(backend)
    verbose=verbose_from_htc_callback(record,initial,backend=backend)
    source, adjusted, frame, secondary = struct.unpack_from('<QQII',record)
    if backend == 'rust':
        from .rust_tracking import library
        millis=library().srl_clock_timestamp_ms(adjusted)
    else:
        millis=(adjusted & 0xffffffff)//1000
    clock = WearableClockMetadata(source,adjusted,frame,secondary,millis)
    return HtcCallbackSample(frame,clock.htc_timestamp_div1000,bytes(verbose),clock_metadata=clock)

def htc_sample_from_wearable(fields,*,clock_offset,allow_partial=False,backend=None,payload_backend=None):
    """Compose source-checked header math with the provisional verbose adapter.

    Caller must supply an independently obtained synchronization offset. The
    combined 32-bit/64-bit layout adapter has not been validated on hardware.
    """
    from .wearable_clock import wearable_clock_metadata
    fields=tuple(fields)
    backend=tracking_numeric_backend(backend)
    clock=wearable_clock_metadata(fields,offset=clock_offset,allow_partial=allow_partial,backend=backend)
    verbose=verbose_from_wearable(fields,allow_partial=allow_partial,backend=backend,payload_backend=payload_backend)
    source_fields=frozenset(field.field_id for field in fields) if allow_partial else None
    return HtcCallbackSample(clock.source_frame,clock.htc_timestamp_div1000,verbose.verbose_bytes,verbose.convergence,source_fields,clock)

def require_per_eye_fields(fields):
    from .tobii_wearable import DecodeError
    required = {1,2,3,4,5,6,7,8,9,10,11,12,13,16,17}
    if not required.issubset(field.field_id for field in fields):
        raise DecodeError('Incomplete per-eye measurement profile')


def measurements_from_wearable(fields,*,backend=None,payload_backend=None):
    """Join recovered service conversions to HTC's per-eye measurement mapping.

    Require the explicit full per-eye field profile, avoiding valid-looking
    zeros from omitted source fields. No trained weights or DLLs are needed.
    No combined gaze, time conversion or user calibration is invented.
    """
    from .tobii_wearable import wearable_native_record, wearable_callback_record
    fields=tuple(fields)
    require_per_eye_fields(fields)
    backend=tracking_numeric_backend(backend)
    from .wire_backend import wire_backend
    payload_backend=wire_backend(payload_backend)
    callback=wearable_callback_record(wearable_native_record(fields,backend=payload_backend),backend=payload_backend)
    left=single_eye_from_wearable(engine_eye_from_service(callback[0x10:0x58],backend=backend),backend=backend)
    right=single_eye_from_wearable(engine_eye_from_service(callback[0x58:0xa0],backend=backend),backend=backend)
    timestamp=struct.unpack_from('<Q',callback,0)[0]
    return EyeMeasurementSample(timestamp,bytes(left),bytes(right))
