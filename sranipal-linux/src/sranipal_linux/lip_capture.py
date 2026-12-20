"""Experimental V4L2 facial-camera capture via OpenCV.

Opening is explicit and configures the selected camera. It is hardware
unverified. This requires 400x400 YUYV raw bytes, matching the Windows
module's YUY2 media subtype and dimensions; no automatic BGR conversion is
accepted. Mode/packing selection remains the caller's explicit choice.
"""
from dataclasses import dataclass
from functools import cached_property
import math
import time
import numpy as np
from .lip_discovery import FacialCameraCandidate

class FacialCaptureError(RuntimeError):pass

class FacialFrameWaitTimeout(TimeoutError):
    """The V4L2 wait expired with the stream still open and buffers requeued."""

@dataclass(frozen=True)
class FacialFrame:
    sequence: int
    host_monotonic_ns: int
    pixels: bytes
    device_sequence: int | None = None
    device_monotonic_ns: int | None = None
    timestamp_source: str | None = None
    def array(self):return np.frombuffer(self.pixels,dtype=np.uint8).reshape(400,800).copy()

    @cached_property
    def _swapped_pixels(self):
        from .lip_camera import pack_camera_frame
        image=np.frombuffer(self.pixels,dtype=np.uint8).reshape(400,800)
        return pack_camera_frame(image,swap_halves=True).tobytes()

    def packed_pixels(self,*,swap_halves):
        if type(swap_halves) is not bool:
            raise ValueError('Explicit packing mode is required')
        if not isinstance(self.pixels,bytes) or len(self.pixels)!=320000:
            raise FacialCaptureError('Expected 320000 immutable camera bytes')
        return self._swapped_pixels if swap_halves else self.pixels

class FacialCapture:
    def __init__(self,candidate,*,backend=None,clock=time.monotonic_ns):
        if not isinstance(candidate,FacialCameraCandidate):raise TypeError('Select a discovered facial-camera candidate')
        if backend is None:
            import cv2 as backend
        self.cv=backend;self.clock=clock;self.capture=None;self.sequence=0
        self._backend_error = getattr(backend, 'error', ())
        capture = None
        try:
            capture = backend.VideoCapture(candidate.node,backend.CAP_V4L2)
            if not capture.isOpened():raise FacialCaptureError('Could not open selected facial camera')
            fourcc=backend.VideoWriter_fourcc(*'YUYV')
            for prop,value in ((backend.CAP_PROP_CONVERT_RGB,0),(backend.CAP_PROP_FOURCC,fourcc),
                               (backend.CAP_PROP_FRAME_WIDTH,400),(backend.CAP_PROP_FRAME_HEIGHT,400)):
                if not capture.set(prop,value):raise FacialCaptureError('Camera rejected requested raw format')
            for prop,expected in ((backend.CAP_PROP_FOURCC,fourcc),(backend.CAP_PROP_FRAME_WIDTH,400),
                                  (backend.CAP_PROP_FRAME_HEIGHT,400),(backend.CAP_PROP_CONVERT_RGB,0)):
                actual=capture.get(prop)
                if not math.isfinite(actual) or int(actual)!=expected:
                    raise FacialCaptureError('Camera did not negotiate the requested raw format')
            self.capture=capture
        except self._backend_error as error:
            raise FacialCaptureError('OpenCV could not configure the selected facial camera') from error
        finally:
            if capture is not None and self.capture is None:
                self._release(capture)

    def _release(self, capture):
        try:
            capture.release()
        except self._backend_error as error:
            raise FacialCaptureError('OpenCV failed to release the facial camera') from error

    def reported_fps(self):
        prop=getattr(self.cv,'CAP_PROP_FPS',None)
        if self.capture is None or prop is None:
            return None
        try:
            value=self.capture.get(prop)
        except (OSError,RuntimeError,getattr(self.cv,"error",RuntimeError)):
            return None
        return value if math.isfinite(value) and value>0 else None

    def read(self):
        if self.capture is None:raise FacialCaptureError('Facial camera is closed')
        try:
            ok,frame=self.capture.read()
        except self._backend_error as error:
            raise FacialCaptureError('OpenCV facial camera frame read failed') from error
        if not ok:raise FacialCaptureError('Facial camera frame read failed')
        if not isinstance(frame,np.ndarray) or frame.dtype!=np.uint8 or frame.shape not in ((400,400,2),(400,800)):
            raise FacialCaptureError('Camera returned unexpected raw frame layout')
        pixels=np.ascontiguousarray(frame).tobytes()
        if len(pixels)!=320000:raise FacialCaptureError('Unexpected camera frame size')
        sample=FacialFrame(self.sequence,self.clock(),pixels)
        self.sequence=(self.sequence+1)&0xffffffff
        return sample

    def close(self):
        if self.capture is not None:
            capture=self.capture;self.capture=None;self._release(capture)
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
