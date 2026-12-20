"""Source-derived HTC eye-device time-sync retry control flow.

This is a host-independent model. The injected callbacks do not imply a
working Tobii device or a Linux implementation of the original engine APIs.
"""
from dataclasses import dataclass

@dataclass(frozen=True)
class TimeSyncRetryResult:
    status: int
    attempts: int

def reference_timesync_retry(process_callbacks,update_timesync,*,limit=1000):
    """Execute the HTC device's bounded process/update loop.

    The original initializes its limit to 1000, decrements before checking,
    ignores the callback-processing result and succeeds only when the update
    returns zero. Supplied callables represent the two engine functions. This
    function does not connect to or command a device by itself.
    """
    if not callable(process_callbacks) or not callable(update_timesync):
        raise TypeError('Expected callback-processing and time-sync callables')
    if type(limit) is not int or not 0<=limit<=1000:
        raise ValueError('Expected a limit from 0 to the reference default 1000')
    for attempt in range(1,limit):
        process_callbacks()
        result=update_timesync()
        if type(result) is not int or not -(1<<31)<=result<(1<<31):
            raise ValueError('Expected signed 32-bit update status')
        if result==0:return TimeSyncRetryResult(0,attempt)
    return TimeSyncRetryResult(-1,max(0,limit-1))
