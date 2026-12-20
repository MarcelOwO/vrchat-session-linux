"""Numerical eye-status history from EyePredictionModule 1.3.1.1.

This computes the byte passed to SetEyeStatus; its device meaning and
physical HID effects are not established here. No I/O.
"""
import math
import struct
import time

def _bin(value):
    if isinstance(value,bool):raise ValueError('Expected a finite eye value')
    try:value=struct.unpack('<f',struct.pack('<f',value))[0]
    except (TypeError,OverflowError,struct.error) as error:raise ValueError('Invalid eye value') from error
    if not math.isfinite(value):raise ValueError('Expected a finite eye value')
    return 1 if value>.6 else 0 if value>.4 else -1

class EyeStatusHistory:
    """Track an explicitly initialized pair of 16-slot histories.

    The original uses a process-global index. This object owns its index and
    must be shared by callers seeking the same scheduling policy. ``evaluate``
    is explicit because the original clock and device-write lifecycle are not
    yet reproduced. The source sums slots 0..14, excluding slot 15.
    """
    def __init__(self,first,second,*,index):
        first,second=tuple(first),tuple(second)
        if any(len(values)!=16 or any(type(v) is not int or v not in (-1,0,1) for v in values)
               for values in (first,second)):
            raise ValueError('Supply two 16-slot histories with values -1, 0 or 1')
        if type(index) is not int or not 0<=index<=15:raise ValueError('Expected history index 0..15')
        self._history=[list(first),list(second)];self.index=index

    @property
    def histories(self):return tuple(tuple(eye) for eye in self._history)

    @classmethod
    def fresh_process(cls):
        """Use zeroed object memory and initial global index from the DLL.

        The source global index is not reset for subsequent objects; this
        constructor represents a fresh process before any status updates.
        """
        return cls((0,)*16,(0,)*16,index=0)

    def record(self,first,second):
        values=(_bin(first),_bin(second)) # Validate before changing state.
        self.index=0 if self.index>=15 else self.index+1
        for eye,value in zip(self._history,values):eye[self.index]=value
        return self.index

    def evaluate(self):
        """Evaluate current history; does not send a HID report."""
        flags=[]
        for eye in self._history:
            recent=older=0
            for slot in range(15):
                distance=self.index-slot if self.index>slot else self.index+15-slot
                if distance<5:recent+=eye[slot]
                else:older+=eye[slot]
            flags.append(recent>(0 if abs(older)>6 else 3))
        return int(any(flags))

def _timestamp(value):
    if type(value) is not int or not 0<=value<(1<<63):
        raise ValueError('Expected a nonnegative signed-64-bit monotonic nanosecond timestamp')
    return value

class EyeStatusScheduler:
    """Reproduce the reference's send gate without performing device I/O.

    Record samples in ``history`` first, then ask ``attempt`` whether a status
    is due. Complete an emitted attempt exactly once with the emulated
    SetEyeStatus return code and, on success, a fresh monotonic timestamp.
    This code is distinct from the underlying HID transport result: the
    original sender does not propagate HidD_SetFeature's boolean result in its
    observed send branch. Pending
    attempts cannot be retried or guessed when their outcome is uncertain.
    """
    def __init__(self,history,*,last_success_ns=0):
        if not isinstance(history,EyeStatusHistory):raise TypeError('Expected EyeStatusHistory')
        self.history=history;self.last_success_ns=_timestamp(last_success_ns);self.pending=None

    def attempt(self,now_ns):
        now=_timestamp(now_ns)
        if self.pending is not None:raise RuntimeError('Prior eye-status attempt has not completed')
        # The source converts the signed nanosecond duration to seconds as a
        # binary64 value, then multiplies by 1000 before comparing to 1000.
        elapsed_ms=(float(now-self.last_success_ns)/1_000_000_000.0)*1000.0
        if elapsed_ms<=1000.0:return None
        self.pending=self.history.evaluate()
        return self.pending

    def complete(self,return_code,*,completed_ns=None):
        if self.pending is None:raise RuntimeError('No eye-status attempt is pending')
        if type(return_code) is not int or not -(1<<31)<=return_code<(1<<31):
            raise ValueError('Expected a signed 32-bit return code')
        if return_code==0:self.last_success_ns=_timestamp(completed_ns)
        elif completed_ns is not None:raise ValueError('Completion time applies only to successful calls')
        self.pending=None
        return return_code==0

    def attempt_report(self,now_ns):
        """Build a due feature report; this does not send it to a device."""
        from .eye_hid import build_tracking_status
        value=self.attempt(now_ns)
        return None if value is None else build_tracking_status(value)

class EyeStatusController:
    """Drive the recovered send policy through an explicitly supplied sender.

    The sender returns the SetEyeStatus-level status, not a HID boolean.
    Construction performs no I/O. If a send raises or returns an invalid
    status, its outcome remains pending and further frames must wait for
    explicit reconciliation through the scheduler.
    """
    def __init__(self,scheduler,sender,*,clock_ns=time.monotonic_ns):
        if not isinstance(scheduler,EyeStatusScheduler):raise TypeError('Expected EyeStatusScheduler')
        if not callable(sender) or not callable(clock_ns):raise TypeError('Expected sender and clock')
        self.scheduler=scheduler;self.sender=sender;self.clock_ns=clock_ns
        self.attempts=0;self.last_return_code=None

    def check_ready(self):
        if self.scheduler.pending is not None:raise RuntimeError('Eye-status send outcome is unresolved')

    def send_if_due(self):
        self.check_ready()
        report=self.scheduler.attempt_report(self.clock_ns())
        if report is None:return None
        self.attempts+=1
        status=self.sender(report)
        self.scheduler.complete(status,completed_ns=self.clock_ns() if type(status) is int and status==0 else None)
        self.last_return_code=status
        return status


class PredictorStatusState:
    """Status fields with DLL lifetime across successive eye sessions of one host."""
    def __init__(self):
        self.legacy = EyeStatusScheduler(EyeStatusHistory.fresh_process())
        self.v2_index = 0
        self.v2 = None
        self.v2_generation = None


class PredictorStatusDispatch:
    """Owner-thread status dispatch for independent running prediction modules."""
    def __init__(self, sender, state, clock_ns, active_modules):
        self.state = state
        self.sender = sender
        self.clock_ns = clock_ns
        self.active_modules = active_modules
        self.legacy = EyeStatusController(state.legacy, sender, clock_ns=clock_ns)
        self.v2 = None
        self.v2_generation = None

    def publish(self, v2_values, legacy_values, *, scope=None):
        # A standalone service owns one v2 predictor. A hosted runtime can
        # have different, independently bypassed v1 and v2 consumers.
        # Hosted processing can finish just before a concurrent lifecycle
        # change. Its queued result carries the producing object's generation;
        # do not attribute it to whichever object exists at dispatch time.
        kinds, generation = (scope if scope is not None else
                             self.active_modules() if self.active_modules else ((14,), 0))
        if 14 in kinds and v2_values is not None:
            if self.state.v2 is None or self.state.v2_generation != generation:
                history = EyeStatusHistory((0,)*16, (0,)*16, index=self.state.v2_index)
                self.state.v2 = EyeStatusScheduler(history)
                self.state.v2_generation = generation
            if self.v2 is None or self.v2.scheduler is not self.state.v2:
                # The sender belongs to this connection; numeric history and
                # an unresolved send belong to the still-existing predictor.
                self.v2 = EyeStatusController(self.state.v2, self.sender, clock_ns=self.clock_ns)
            self.v2_generation = generation
            self.v2.check_ready()
            self.state.v2_index = self.v2.scheduler.history.record(*v2_values[:2])
            self.v2.send_if_due()
        if 12 in kinds and legacy_values is not None:
            self.legacy.check_ready()
            self.legacy.scheduler.history.record(*legacy_values[:2])
            self.legacy.send_if_due()
