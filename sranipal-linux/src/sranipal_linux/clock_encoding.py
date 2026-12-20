"""HTC camera-to-SDK clock word encoding; no clock source or epoch inferred.

The original camera splits a system-clock value into two 20-bit words and
its SDK reconstructs them. This represents the low 40 bits of a microsecond
system clock. Windows and Linux monotonic clocks have different epochs;
relationship to device and image timestamps remains unresolved.
"""
import time
from .tracking_numerics import tracking_numeric_backend

def encode_clock_words(value,*,backend=None):
    if type(value) is not int or not -(1<<63)<=value<(1<<63):
        raise ValueError('Expected a signed 64-bit source clock value')
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import library
        words=library().srl_clock_encode(value)
        return words&0xffffffff,words>>32
    return value&0xfffff,(value>>20)&0xfffff

def decode_clock_words(low,high,*,backend=None):
    if any(type(x) is not int or not 0<=x<=0xfffff for x in (low,high)):
        raise ValueError('Clock words must be 20-bit unsigned integers')
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import library
        return library().srl_clock_decode(low,high)
    return low | (high<<20)

def linux_sdk_clock(*,clock_ns=time.monotonic_ns,backend=None):
    """Linux monotonic microseconds represented with the source SDK's 40 bits.

    This is a Linux clock with its own epoch, not a synchronized device clock.
    The 40-bit representation wraps approximately every 12.7 days.
    """
    value=clock_ns()
    if type(value) is not int or value<0:raise ValueError('Expected a nonnegative nanosecond clock')
    if tracking_numeric_backend(backend) == 'rust':
        from .rust_tracking import library
        # Preserve the existing unbounded Python clock contract. Reduction by
        # a complete 40-bit microsecond period retains division remainders.
        return library().srl_linux_sdk_clock(value%((1<<40)*1000))
    return (value//1000)&((1<<40)-1)
