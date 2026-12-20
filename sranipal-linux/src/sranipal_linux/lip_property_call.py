"""Source-derived Windows camera property-call model; no device access."""
from dataclasses import dataclass
import struct

PROPERTY_SET_GUID_BYTES=bytes.fromhex('da0bcb2c3163db4f850e79054dbd5671')

@dataclass(frozen=True)
class PropertyCallResult:
    status: int
    buffer: bytes
    attempts: int

def property_header(direction,node,*,padding=bytes(4)):
    """Build the 32-byte property descriptor supplied to the Windows method.

    The source does not initialize its last four stack bytes. Padding is
    explicitly supplied and is not asserted to have any device meaning.
    """
    if direction not in ('get','set'):raise ValueError('Expected get or set')
    if type(node) is not int or not 0<=node<=0xffffffff:raise ValueError('Expected uint32 node')
    if not isinstance(padding,bytes) or len(padding)!=4:raise ValueError('Expected four padding bytes')
    flag=0x10000001 if direction=='get' else 0x10000002
    return PROPERTY_SET_GUID_BYTES+struct.pack('<III',2,flag,node)+padding

def call_property_with_retry(direction,node,buffer,operation,wait):
    """Invoke an injected property operation using the original retry gate.

    ``operation(header, buffer)`` returns (signed HRESULT, updated buffer).
    This models only the lower-level property method and does not open a device.
    """
    header=property_header(direction,node)
    if not isinstance(buffer,bytes) or not 1<=len(buffer)<=65536:raise ValueError('Expected bounded report bytes')
    if not callable(operation) or not callable(wait):raise TypeError('Expected callable operation and wait')
    for attempt in range(12):
        status,result=operation(header,buffer)
        if type(status) is not int or not -(1<<31)<=status<(1<<31):raise ValueError('Expected signed HRESULT')
        if not isinstance(result,bytes) or len(result)!=len(buffer):raise ValueError('Expected complete property buffer')
        buffer=result
        if status==0 or attempt==11:break
        wait(.001)
    return PropertyCallResult(status,buffer,attempt+1)
