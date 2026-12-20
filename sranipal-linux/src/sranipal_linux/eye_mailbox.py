"""HTC callback/worker/consumer measurement buffering, without device I/O.

Recovered EyeCameraDevice VA7f30, VA95db..971b and VA7a40. This is a
single-threaded translation of their state transitions; callers serialize
access. It does not establish image/gaze clock correspondence.
"""
from .eye_measurements import HtcCallbackSample,sample_from_htc_callback
from .frames import Verbose
import struct

# These are the exact binary32 constants in EyeCameraDevice's check.
_CALIBRATION_LOW, _CALIBRATION_HIGH = struct.unpack('<2f', struct.pack('<2f', .35, .65))

class HtcMeasurementMailbox:
    def __init__(self,*,backend=None):
        from .tracking_numerics import tracking_numeric_backend
        self.tracking_numeric_backend=tracking_numeric_backend(backend)
        empty=HtcCallbackSample(0,0,bytes(200))
        self.ring=[empty]*5;self.staged=[empty]*5
        self.write_index=0;self.read_index=0;self.latest_index=0
        self.pending=False;self.state=0;self.stopped=False

    def callback(self,record):
        index=self.write_index
        sample=sample_from_htc_callback(record,Verbose.from_buffer_copy(self.ring[index].verbose_bytes),
                                       backend=self.tracking_numeric_backend)
        self.callback_sample(sample)

    def callback_sample(self,sample):
        """Enqueue an already converted HTC-layout sample."""
        if not isinstance(sample,HtcCallbackSample) or len(sample.verbose_bytes)!=200:
            raise ValueError('Expected a complete HTC callback sample')
        index=self.write_index
        self.ring[index]=sample;self.latest_index=index
        self.write_index=(index+1)%5
        if self.write_index==self.read_index:self.write_index=(self.write_index+1)%5
        self.pending=True

    def worker_step(self):
        if not self.pending:return False
        published=False
        if self.state!=2:
            index=self.latest_index
            self.staged[index]=self.ring[index]
            self.read_index=index;self.state=2;published=True
        # The original clears the notification even when an unread staged
        # frame prevents publication. Do not invent a queued notification.
        self.pending=False
        return published

    def consume(self):
        if self.stopped:return 1031,None
        if self.state!=2:return 13,None
        sample=self.staged[self.read_index]
        self.state=1
        return 0,sample

    def is_user_calibration_needed(self):
        """Replicate the device's heuristic on its latest indexed staged slot.

        This is a pupil-position heuristic, not a test of stored calibration
        quality. As in the original it neither checks validity bits nor waits
        for a frame; an empty/stale staged slot can therefore report needed.
        Callers must serialize access with the mailbox worker.
        """
        sample = self.staged[self.latest_index]
        present = sample.source_fields
        for field, offset in ((16, 0x2c), (17, 0x5c)):
            if present is None or field in present:
                position = struct.unpack_from('<f', sample.verbose_bytes, offset)[0]
                if _CALIBRATION_LOW < position < _CALIBRATION_HIGH:
                    return False
        if present is not None and not {16, 17}.issubset(present):
            raise RuntimeError('Pupil positions are incomplete; calibration status is unknown')
        return True
