"""Source-backed wearable callback clock/header conversion.

The 64-bit stream engine adds an external synchronization offset to the
wire timestamp and carries the two following uint32 values. The HTC camera
then reads the adjusted clock's low 32 bits /1000 and the first uint32 value.
Obtaining a valid offset and matching image frames remain separate tasks.
"""
from dataclasses import dataclass
from .tobii_wearable import DecodeError

@dataclass(frozen=True)
class WearableClockMetadata:
    source_timestamp: int
    adjusted_timestamp: int
    source_frame: int
    secondary: int | None
    htc_timestamp_div1000: int

    @property
    def offset_us(self):
        difference = self.adjusted_timestamp - self.source_timestamp
        return ((difference + (1 << 63)) % (1 << 64)) - (1 << 63)

def wearable_clock_metadata(fields,*,offset,allow_partial=False,backend=None):
    if type(offset) is not int or not -(1<<63)<=offset<(1<<63):raise ValueError('Expected signed 64-bit clock offset')
    fields=tuple(fields);values={field.field_id:field.value for field in fields}
    if type(allow_partial) is not bool:raise ValueError('Partial selection must be boolean')
    required = {1,15} if allow_partial else {1,14,15}
    if not required.issubset(values):
        raise DecodeError(f'Incomplete wearable clock fields: missing {sorted(required - values.keys())}')
    timestamp, frame = values[1], values[15]
    if type(timestamp) is not int or not 0<=timestamp<2**64:
        raise DecodeError('Invalid wearable clock field values')
    for key in (14,15):
        if key in values and (type(values[key]) is not int or not 0<=values[key]<2**32):
            raise DecodeError('Invalid wearable clock field values')
    secondary = values.get(14)
    from .tracking_numerics import tracking_numeric_backend
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import library
        lib=library()
        adjusted=lib.srl_clock_adjust(timestamp,offset)
        millis=lib.srl_clock_timestamp_ms(adjusted)
    else:
        adjusted=(timestamp+offset)&((1<<64)-1)
        millis=(adjusted&0xffffffff)//1000
    return WearableClockMetadata(timestamp,adjusted,frame,secondary,millis)
