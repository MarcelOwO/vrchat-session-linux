"""Original facial-camera property exchange control flow, transport injected.

The operations passed here model the Windows helper calls, including their own
internal retry policies. This module does not open a device or define a Linux
property transport. The meaning and hardware effects remain unverified.
"""
from dataclasses import dataclass

@dataclass(frozen=True)
class PropertyExchangeResult:
    status: int
    buffer: bytes
    write_calls: int
    read_calls: int
    last_marker: int
    write_status: int

@dataclass(frozen=True)
class CameraModeQuery:
    exchange: PropertyExchangeResult
    source_mode: bool
    validated_mode: bool | None

def camera_property_exchange(request,write_helper,read_helper,wait):
    """Reproduce LCameraModule's outer property retry and buffer-copy loop.

    ``write_helper(buffer)`` returns a signed HRESULT or (HRESULT, buffer)
    when the lower-level helper changes the report. ``read_helper(buffer)``
    returns (HRESULT, updated buffer); both helpers represent already-retrying
    lower-level functions, not individual device calls. ``wait`` takes 1 ms.
    A nonzero final status or missing 0x56 marker is not a verified reply.
    """
    if not isinstance(request,bytes) or len(request)<2 or len(request)>65536:
        raise ValueError('Expected a bounded request report')
    if any(not callable(item) for item in (write_helper,read_helper,wait)):
        raise TypeError('Expected callable transport helpers and wait')
    def checked(status):
        if type(status) is not int or not -(1<<31)<=status<(1<<31):
            raise ValueError('Expected a signed 32-bit helper status')
        return status
    def write_once(current):
        result=write_helper(current)
        if isinstance(result,tuple) and len(result)==2:
            status,updated=result
            if not isinstance(updated,bytes) or len(updated)!=len(current):raise ValueError('Expected complete property buffer')
            return checked(status),updated
        return checked(result),current
    writes=1;status,request=write_once(request)
    while status!=0 and writes<12:
        wait(.001);status,request=write_once(request);writes+=1
    write_status=status
    # The original proceeds to read even after a write failure.
    result=bytearray(request);reads=0
    for outer in range(12):
        incoming=bytes(len(request))
        for attempt in range(12):
            status,incoming=read_helper(incoming);status=checked(status);reads+=1
            if not isinstance(incoming,bytes) or len(incoming)!=len(request):
                raise ValueError('Read helper must return a complete report buffer')
            if status==0 and incoming[0]==0x56:break
            if attempt<11:wait(.001)
        result[:-1]=incoming[1:]
        if status==0 or outer==11:break
        wait(.001)
    return PropertyExchangeResult(status,bytes(result),writes,reads,incoming[0],write_status)

def query_camera_packing(report_length,write_helper,read_helper,wait):
    """Combine source request, exchange, and mode selection without I/O.

    ``source_mode`` also reflects the original's failure/default behavior;
    ``validated_mode`` is unavailable when the final helper status or response
    marker did not indicate success. Neither establishes physical correctness.
    """
    from .lip_camera import build_camera_mode_request
    if type(report_length) is not int or report_length<18:
        raise ValueError('A complete mode response requires at least 18 bytes')
    exchange=camera_property_exchange(build_camera_mode_request(report_length),write_helper,read_helper,wait)
    mode=exchange.buffer[16]!=0
    valid=mode if exchange.write_status==0 and exchange.status==0 and exchange.last_marker==0x56 else None
    return CameraModeQuery(exchange,mode,valid)

def query_camera_packing_with_property_operation(report_length,node,operation,wait):
    """Run the two recovered retry layers around an injected property method.

    The caller supplies the discovered node ID and operation; no Linux device
    implementation is selected or opened by this function.
    """
    from .lip_property_call import call_property_with_retry
    def write(buffer):
        result=call_property_with_retry('set',node,buffer,operation,wait)
        return result.status,result.buffer
    def read(buffer):
        result=call_property_with_retry('get',node,buffer,operation,wait)
        return result.status,result.buffer
    return query_camera_packing(report_length,write,read,wait)
