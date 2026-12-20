"""One-Euro gaze filter recovered from EyeCameraModule 1.3.1.1.

Inputs are explicit float measurements and camera processing time in seconds.
The original samples its Windows CRT clock in whole milliseconds.
"""
from dataclasses import dataclass
import math


def camera_gaze_time(host_ns):
    """Convert a Linux monotonic timestamp to the camera's whole-millisecond ticks in seconds."""
    return (host_ns // 1_000_000) / 1000.0


@dataclass
class GazeSensitivity:
    """Camera property 2, shared by the camera instances of one runtime host."""
    value: float = .007


def _check_factor(value):
    # The camera rejects ordered out-of-range values. A quiet NaN selects
    # bypass and its original double bits can be read back through the SDK.
    if isinstance(value, bool) or not isinstance(value, (float, int)) or value < 0 or value > 1:
        raise ValueError('Gaze sensitivity is outside the supported range')

class _LowPass:
    def __init__(self):self.value=0.;self.raw=0.;self.initialized=False
    def step(self,value,alpha):
        filtered=alpha*value+(1.-alpha)*self.value if self.initialized else value
        self.value=filtered;self.raw=value;self.initialized=True
        return filtered

class GazeOneEuro:
    def __init__(self,*,sensitivity=.007):
        _check_factor(sensitivity)
        self.frequency=120.;self.min_cutoff=1.;self.beta=float(sensitivity)
        self.derivative_cutoff=1.;self.last_time=-1.
        self.signal=_LowPass();self.derivative=_LowPass()

    def _alpha(self,cutoff):
        tau=1./(6.283185307179586*cutoff)
        interval=1./self.frequency
        return 1./(1.+tau/interval)

    def step(self,value,timestamp):
        if any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x) for x in (value,timestamp)):
            raise ValueError('Expected finite numeric measurement and time')
        if timestamp<0 or (self.last_time>=0 and timestamp<self.last_time):
            raise ValueError('Expected nonnegative monotonic timestamp')
        value=float(value);timestamp=float(timestamp)
        if self.last_time!=-1. and timestamp!=self.last_time:
            self.frequency=1./(timestamp-self.last_time)
        self.last_time=timestamp
        derivative=(value-self.signal.raw)*self.frequency if self.signal.initialized else 0.
        smooth_derivative=self.derivative.step(derivative,self._alpha(self.derivative_cutoff))
        cutoff=self.min_cutoff+self.beta*abs(smooth_derivative)
        return self.signal.step(value,self._alpha(cutoff))

class GazeSmoother:
    """Apply the camera module's 18 scalar filters to a verbose sample.

    Time must be supplied explicitly. Initial filtering is disabled like the
    original module; setting sensitivity below one enables and resets all
    filters. Setting it to one bypasses filtered output but still advances the
    filters as the source's Process path does.
    """
    numeric_backend = 'python'

    def __init__(self, setting=None):
        self._setting = GazeSensitivity() if setting is None else setting
        self.enabled = False
        initial = self._setting.value
        self.filters = [GazeOneEuro(sensitivity=initial) for _ in range(18)]

    @property
    def sensitivity(self):
        return self._setting.value

    def set_sensitivity(self,value):
        _check_factor(value)
        self._setting.value=float(value);self.enabled=value<1
        if self.enabled:self.filters=[GazeOneEuro(sensitivity=value) for _ in range(18)]

    def apply(self,verbose,timestamp):
        from .frames import Verbose
        if not isinstance(verbose,Verbose):raise TypeError('Expected Verbose gaze data')
        if isinstance(timestamp,bool) or not isinstance(timestamp,(int,float)) or not math.isfinite(timestamp) or timestamp<0:
            raise ValueError('Expected nonnegative finite timestamp')
        vectors=(verbose.combined.eye.origin_mm,verbose.combined.eye.direction,
                 verbose.left.origin_mm,verbose.left.direction,verbose.right.origin_mm,verbose.right.direction)
        values=[float(getattr(vector,axis)) for vector in vectors for axis in ('x','y','z')]
        if not all(math.isfinite(value) for value in values):raise ValueError('Expected finite gaze vectors')
        if any(f.last_time>=0 and timestamp<f.last_time for f in self.filters):raise ValueError('Expected monotonic timestamp')
        filtered=[f.step(value,timestamp) for f,value in zip(self.filters,values)]
        output=Verbose.from_buffer_copy(bytes(verbose))
        if self.enabled:
            result=(output.combined.eye.origin_mm,output.combined.eye.direction,
                    output.left.origin_mm,output.left.direction,output.right.origin_mm,output.right.direction)
            for vector,start in zip(result,range(0,18,3)):
                vector.x,vector.y,vector.z=filtered[start:start+3]
        return output
