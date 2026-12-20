"""Recovered Tobii offset estimator and explicit experimental sampling.

The 64-bit engine samples host-before, host-after, and device timestamps in
microseconds. It ignores samples over 6000 us round-trip, keeps ten accepted
samples, and chooses the offset with the smallest age-weighted round trip
within a 30-second window. Device time units and behavior must still be
verified on hardware.
"""
from dataclasses import dataclass
import errno
import struct

def legacy_clock_request(*,backend=None):
    """Construct the service's 22-byte legacy clock-query payload."""
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_time_sync import codec
        return codec(1)
    return struct.pack('<II',0,1)+bytes(14)

def parse_legacy_clock_response(data,*,backend=None):
    """Decode the two little-endian 32-bit time parts used by the service."""
    if not isinstance(data,bytes) or len(data)!=22:
        raise ValueError('Expected a complete 22-byte legacy clock response')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_time_sync import codec
        return struct.unpack('<Q',codec(2,data))[0]
    seconds,microseconds=struct.unpack_from('<II',data,12)
    return seconds*1000000+microseconds

def parse_ctrl1_clock_response(data,*,backend=None):
    if not isinstance(data,bytes) or len(data)!=8:raise ValueError('Expected a complete 8-byte ctrl1 clock response')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_time_sync import codec
        data=codec(3,data)
    return struct.unpack('<Q',data)[0]

def tracker_clock_setup(kind,*,backend=None):
    """Return USB setup fields only; this function performs no device I/O."""
    if kind not in ('ctrl1','legacy-out','legacy-in'):raise ValueError('Unknown tracker clock request')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_time_sync import codec
        return struct.unpack('<BBHHH',codec({'ctrl1':4,'legacy-out':5,'legacy-in':6}[kind]))
    return {'ctrl1':(0xc1,0x46,1,0,8),'legacy-out':(0x41,0x45,1,0,22),'legacy-in':(0xc1,0x45,1,0,22)}[kind]

@dataclass(frozen=True)
class SyncSample:
    host_before: int
    host_after: int
    device_time: int
    @property
    def delay(self):return self.host_after-self.host_before
    @property
    def offset(self):return (self.host_before+self.host_after)//2-self.device_time

class TimeSyncEstimator:
    def __new__(cls,*,backend=None):
        if cls is TimeSyncEstimator:
            from .wire_backend import wire_backend
            if wire_backend(backend)=='rust':
                from .rust_time_sync import RustTimeSyncEstimator
                return object.__new__(RustTimeSyncEstimator)
        return object.__new__(cls)
    def __init__(self,*,backend=None):
        self.backend='python';self.samples=[];self.offset=None;self.selected_sample=None;self.last_sample=None
    def update(self,before,after,device):
        if any(type(x) is not int or not 0<=x<2**62 for x in (before,after,device)):
            raise ValueError('Expected bounded nonnegative microsecond timestamps')
        if after<before or (self.samples and after<self.samples[-1].host_after):
            raise ValueError('Host timestamps must be monotonic')
        sample=SyncSample(before,after,device)
        self.last_sample=sample
        if sample.delay>6000:return False
        self.samples.append(sample)
        if len(self.samples)>10:self.samples.pop(0)
        best_delay=sample.delay;selected=sample
        for old in reversed(self.samples):
            age=after-old.host_after
            if age>30000000:break
            weighted=(age//30000+1)*old.delay
            if weighted<best_delay:selected=old
            best_delay=min(best_delay,weighted)
        self.selected_sample=selected
        self.offset=selected.offset
        return True
    def reset(self):self.samples.clear();self.offset=None;self.selected_sample=None;self.last_sample=None

def sample_ctrl1_clock(transport,estimator,deadline,*,clock_ns):
    """Take one explicit control-read sample using a host monotonic clock.

    The original service selects ctrl1 based on a capability probe. The caller
    is responsible for selecting a supported profile; no probing or fallback
    device writes occur here. Real-device units and latency are unverified.
    """
    before=clock_ns()//1000
    try:
        device=transport.read_tracker_clock_ctrl1(deadline)
    except OSError as error:
        if error.errno != errno.ETIMEDOUT:
            raise
        # The submitted control IN produced no timestamp. Keep the last
        # accepted offset and let the service schedule its next sample.
        return False
    after=clock_ns()//1000
    return estimator.update(before,after,device)

def sample_legacy_clock(transport,estimator,deadline,*,clock_ns):
    """Explicitly sample the legacy two-transfer clock path."""
    before=clock_ns()//1000
    device=transport.read_tracker_clock_legacy(deadline)
    after=clock_ns()//1000
    return estimator.update(before,after,device)
