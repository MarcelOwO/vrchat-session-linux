"""Experimental nonblocking, single-plane V4L2 facial capture.

This selects YUYV 400x400 and uses mmap streaming. Linux ABI and format
negotiation are checked; compatibility with the physical tracker is unverified.
"""
from contextlib import ExitStack
import ctypes as C
import errno
import fcntl
import math
import mmap
import os
import select
import time

from .lip_capture import FacialCaptureError,FacialFrame,FacialFrameWaitTimeout
from .lip_discovery import FacialCameraCandidate,verify_open_camera
from .lip_uvc import FacialSensorControlError

U32=C.c_uint32
class Capability(C.Structure):
    _fields_=[('driver',C.c_ubyte*16),('card',C.c_ubyte*32),('bus_info',C.c_ubyte*32),('version',U32),('capabilities',U32),('device_caps',U32),('reserved',U32*3)]
class CaptureParameters(C.Structure):
    _fields_=[('capability',U32),('capturemode',U32),('numerator',U32),('denominator',U32),
              ('extendedmode',U32),('readbuffers',U32),('reserved',U32*4)]
class ParameterUnion(C.Union):
    _fields_=[('capture',CaptureParameters),('raw',C.c_ubyte*200)]
class StreamParameters(C.Structure):
    _fields_=[('type',U32),('parm',ParameterUnion)]
class Pix(C.Structure):
    _fields_=[(name,U32) for name in ('width','height','pixelformat','field','bytesperline','sizeimage','colorspace','priv','flags','ycbcr_enc','quantization','xfer_func')]
class FormatUnion(C.Union):
    _fields_=[('pix',Pix),('raw',C.c_ubyte*200),('align',C.c_void_p)]
class Format(C.Structure):
    _fields_=[('type',U32),('fmt',FormatUnion)]
class RequestBuffers(C.Structure):
    _fields_=[('count',U32),('type',U32),('memory',U32),('capabilities',U32),('flags',C.c_ubyte),('reserved',C.c_ubyte*3)]
class Timeval(C.Structure):
    _fields_=[('sec',C.c_long),('usec',C.c_long)]
class Timecode(C.Structure):
    _fields_=[('type',U32),('flags',U32),('frames',C.c_ubyte),('seconds',C.c_ubyte),('minutes',C.c_ubyte),('hours',C.c_ubyte),('userbits',C.c_ubyte*4)]
class Memory(C.Union):
    _fields_=[('offset',U32),('userptr',C.c_ulong),('planes',C.c_void_p),('fd',C.c_int32)]
class Buffer(C.Structure):
    _fields_=[('index',U32),('type',U32),('bytesused',U32),('flags',U32),('field',U32),('timestamp',Timeval),('timecode',Timecode),('sequence',U32),('memory',U32),('m',Memory),('length',U32),('reserved2',U32),('request_fd',C.c_int32)]

def _ioc(direction,number,typ):return (direction<<30)|(C.sizeof(typ)<<16)|(ord('V')<<8)|number
QUERYCAP=_ioc(2,0,Capability);S_FMT=_ioc(3,5,Format);REQBUFS=_ioc(3,8,RequestBuffers)
G_PARM=_ioc(3,21,StreamParameters)
TRY_FMT=_ioc(3,64,Format)
QUERYBUF=_ioc(3,9,Buffer);QBUF=_ioc(3,15,Buffer);DQBUF=_ioc(3,17,Buffer)
STREAMON=_ioc(1,18,C.c_int);STREAMOFF=_ioc(1,19,C.c_int)
_CAPTURE=1;_MMAP=1;_YUYV=int.from_bytes(b'YUYV','little');_FIELD_NONE=1
_CAP_CAPTURE=1;_CAP_STREAMING=0x04000000;_CAP_DEVICE=0x80000000;_BUFFER_ERROR=0x40
_TIMESTAMP_MASK=0xe000;_TIMESTAMP_MONOTONIC=0x2000;_TSTAMP_SRC_MASK=0x70000

def _supports_capture(cap):
    flags = cap.device_caps if cap.capabilities & _CAP_DEVICE else cap.capabilities
    return flags & (_CAP_CAPTURE | _CAP_STREAMING) == (_CAP_CAPTURE | _CAP_STREAMING)

def _tracker_format():
    fmt = Format()
    fmt.type = _CAPTURE
    pix = fmt.fmt.pix
    pix.width, pix.height = 400, 400
    pix.pixelformat, pix.field = _YUYV, _FIELD_NONE
    return fmt

def _is_tracker_format(pix):
    return (pix.width, pix.height, pix.pixelformat, pix.field) == (400, 400, _YUYV, _FIELD_NONE)

def probe_capture_node(candidate):
    """Return True for an exact format, False for a mismatch, None if TRY_FMT is unavailable."""
    from .facial_discovery_backend import facial_discovery_backend
    if facial_discovery_backend()=='rust':
        from .rust_facial_discovery import probe
        return probe(candidate)
    fd = os.open(candidate.node, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        verify_open_camera(candidate, fd)
        cap = Capability()
        fcntl.ioctl(fd, QUERYCAP, cap, True)
        if not _supports_capture(cap):
            return False
        fmt = _tracker_format()
        try:
            fcntl.ioctl(fd, TRY_FMT, fmt, True)
        except OSError as error:
            if error.errno == errno.ENOTTY:
                return None
            if error.errno == errno.EINVAL:
                return False
            raise
        return _is_tracker_format(fmt.fmt.pix)
    finally:
        os.close(fd)

class FacialV4L2Capture:
    def __new__(cls,candidate,*,io_backend=None,**kwargs):
        if cls is FacialV4L2Capture:
            from .v4l2_backend import v4l2_backend
            from .uvc_backend import uvc_backend
            selected=v4l2_backend(io_backend)
            if uvc_backend()=='rust' and selected!='rust':raise ValueError('Native UVC requires SRANIPAL_LINUX_V4L2=rust')
            if selected=='rust':
                from .rust_v4l2 import RustFacialV4L2Capture
                return object.__new__(RustFacialV4L2Capture)
        return object.__new__(cls)

    def __init__(self,candidate,*,timeout=1.,clock=time.monotonic,clock_ns=time.monotonic_ns,
                 opener=os.open,closer=os.close,ioctl=fcntl.ioctl,mapper=mmap.mmap,poller=select.poll,packing_query=None,enable_facial_stream=False,configure_facial_sensor=False,io_backend=None):
        self.io_backend='python'
        if not isinstance(candidate,FacialCameraCandidate):raise TypeError('Select a discovered facial-camera candidate')
        if isinstance(timeout,bool) or not isinstance(timeout,(int,float)) or not math.isfinite(timeout) or timeout<=0:raise ValueError('Timeout must be positive and finite')
        if packing_query is not None and not callable(packing_query):raise TypeError('Expected packing query callable')
        # These definitions follow the 64-bit Linux V4L2 ABI.
        if C.sizeof(C.c_void_p)!=8 or C.sizeof(Format)!=208 or C.sizeof(Buffer)!=88:
            raise FacialCaptureError('Unsupported V4L2 ABI')
        self.fd=None;self.maps=[];self.streaming=False;self.sequence=0
        self.damaged_frames=0
        self.short_frames=0
        self.last_driver_sequence = None
        self.missing_driver_frames = 0
        self.superseded_frames = 0
        self.driver_frame_age_ms = None
        self.driver_sequence_discontinuities = 0
        self.detected_swap_halves=None
        self.stream_start_exchange = None
        self._cleanup = ExitStack()
        self.timeout=float(timeout);self.clock=clock;self.clock_ns=clock_ns
        self._close=closer;self._ioctl=ioctl;self._mapper=mapper;self._poller=poller
        control = None
        try:
            self.fd=opener(candidate.node,os.O_RDWR|os.O_NONBLOCK|os.O_CLOEXEC|os.O_NOFOLLOW)
            self._cleanup.callback(self._close, self.fd)
            verify_open_camera(candidate,self.fd)
            cap=Capability();self._call(QUERYCAP,cap)
            if not _supports_capture(cap):
                raise FacialCaptureError('Camera does not support single-plane streaming capture')
            if configure_facial_sensor:
                from .lip_uvc import FacialStreamControl
                control = FacialStreamControl(candidate, self.fd)
                # Release handles partial initialization as well as normal exit.
                self._cleanup.callback(control.set_enabled, False, wait_for_reply=True)
                self._cleanup.callback(control.release_sensor)
                control.configure_sensor()
            if packing_query is not None:
                self._read_packing(packing_query)
            fmt=_tracker_format()
            self._call(S_FMT,fmt)
            pix=fmt.fmt.pix
            if not _is_tracker_format(pix):
                raise FacialCaptureError('Camera did not accept progressive 400x400 YUYV')
            self.stride=pix.bytesperline
            if self.stride<800 or self.stride>65536:raise FacialCaptureError('Invalid camera row stride')
            self.required=self.stride*399+800
            if pix.sizeimage<self.required or pix.sizeimage>16*1024*1024:raise FacialCaptureError('Invalid camera image size')
            req=RequestBuffers();req.count=4;req.type=_CAPTURE;req.memory=_MMAP;self._call(REQBUFS,req)
            if not 2<=req.count<=32:raise FacialCaptureError('Invalid camera buffer count')
            for index in range(req.count):
                buf=self._buffer(index);self._call(QUERYBUF,buf)
                if buf.length<self.required or buf.length>16*1024*1024:raise FacialCaptureError('Invalid camera buffer size')
                self.maps.append(mapper(self.fd,buf.length,flags=mmap.MAP_SHARED,prot=mmap.PROT_READ|mmap.PROT_WRITE,offset=buf.m.offset))
                self._cleanup.callback(self.maps[-1].close)
                self._call(QBUF,buf)
            if enable_facial_stream and not configure_facial_sensor:
                from .lip_uvc import FacialStreamControl
                control = FacialStreamControl(candidate, self.fd)
                self._cleanup.callback(control.set_enabled, False)
                control.set_enabled(True)
            self._call(STREAMON,C.c_int(_CAPTURE))
            self.streaming = True
            self._cleanup.callback(self._ioctl, self.fd, STREAMOFF, C.c_int(_CAPTURE), True)
            if configure_facial_sensor:
                # The reference opens its capture graph before Start. Stop has
                # its own switch, separate from the final Release exchange.
                self._cleanup.callback(control.set_enabled, False, wait_for_reply=True)
                self.stream_start_exchange = control.set_enabled(True, wait_for_reply=True)
        except BaseException as error:
            sensor_setup_started = configure_facial_sensor and control is not None
            try:
                self.close()
            except Exception as cleanup_error:
                if sensor_setup_started and isinstance(error, Exception):
                    raise FacialSensorControlError(
                        f'Facial setup failed ({error}); cleanup failed: {cleanup_error}'
                    ) from cleanup_error
            if sensor_setup_started and isinstance(error, (OSError, FacialCaptureError)):
                raise FacialSensorControlError(f'Facial capture failed after sensor setup began: {error}') from error
            raise

    def _read_packing(self, query):
        mode = query(self.fd)
        if type(mode) is not bool:
            raise ValueError('Packing query did not return a mode')
        self.detected_swap_halves = mode

    def _call(self,command,data):self._ioctl(self.fd,command,data,True)
    @staticmethod
    def _buffer(index=0):
        result=Buffer();result.index=index;result.type=_CAPTURE;result.memory=_MMAP;return result

    def reported_fps(self):
        if self.fd is None:
            return None
        params=StreamParameters()
        params.type=_CAPTURE
        try:
            self._call(G_PARM,params)
        except OSError:
            return None
        interval=params.parm.capture
        if interval.numerator and interval.denominator:
            return interval.denominator / interval.numerator
        return None

    def _ready(self, poll, timeout_ms):
        try:
            events = poll.poll(timeout_ms)
        except InterruptedError:
            return False
        if any(flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL) for _, flags in events):
            raise FacialCaptureError('Facial camera disconnected or poll failed')
        return any(flags & (select.POLLIN | select.POLLPRI) for _, flags in events)

    def _complete_buffer(self, buf):
        if self.last_driver_sequence is not None:
            delta = (buf.sequence - self.last_driver_sequence) & 0xffffffff
            if 0 < delta < 0x80000000:
                self.missing_driver_frames += delta - 1
            else:
                self.driver_sequence_discontinuities += 1
        self.last_driver_sequence = buf.sequence
        if buf.flags & _BUFFER_ERROR:
            self.damaged_frames += 1
            return False
        if buf.field != _FIELD_NONE:
            raise FacialCaptureError('Camera returned a non-progressive frame')
        if buf.bytesused < self.required:
            self.short_frames += 1
            return False
        if buf.bytesused > len(self.maps[buf.index]):
            raise FacialCaptureError('Camera byte count exceeds the mapped buffer')
        if (buf.flags & _TIMESTAMP_MASK) == _TIMESTAMP_MONOTONIC:
            if buf.timestamp.sec < 0 or not 0 <= buf.timestamp.usec < 1000000:
                raise FacialCaptureError('Camera returned an invalid monotonic timestamp')
        return True

    def _latest_ready_frame(self, poll):
        # Keep ownership until the chosen image is copied. The pool size bounds
        # each batch, even when the producer is faster than the consumer.
        latest = None
        owned = set()
        with ExitStack() as buffers:
            for index in range(len(self.maps)):
                if index and not self._ready(poll, 0):
                    break
                buf = self._buffer()
                try:
                    self._call(DQBUF, buf)
                except OSError as error:
                    if error.errno in (errno.EAGAIN, errno.EINTR):
                        break
                    raise
                if buf.index >= len(self.maps) or buf.index in owned:
                    raise FacialCaptureError('Camera returned an invalid buffer index')
                owned.add(buf.index)
                buffers.callback(self._call, QBUF, buf)
                if self._complete_buffer(buf):
                    if latest is not None:
                        self.superseded_frames += 1
                    latest = buf
            if latest is None:
                return None
            data = self.maps[latest.index]
            if self.stride == 800:
                pixels = bytes(data[:320000])
            else:
                pixels = b''.join(data[row*self.stride:row*self.stride+800] for row in range(400))
            timestamp = None
            if latest.flags & _TIMESTAMP_MASK == _TIMESTAMP_MONOTONIC:
                timestamp = latest.timestamp.sec * 1000000000 + latest.timestamp.usec * 1000
            source = {0:'end-of-frame', 0x10000:'start-of-exposure'}.get(latest.flags & _TSTAMP_SRC_MASK)
            host = self.clock_ns()
            sample = FacialFrame(self.sequence, host, pixels, latest.sequence, timestamp, source)
        self.driver_frame_age_ms = (host - timestamp) / 1e6 if timestamp is not None and timestamp <= host else None
        self.sequence = (self.sequence + 1) & 0xffffffff
        return sample

    def read(self):
        if self.fd is None:
            raise FacialCaptureError('Facial camera is closed')
        deadline = self.clock() + self.timeout
        poll = self._poller()
        poll.register(self.fd, select.POLLIN | select.POLLPRI | select.POLLERR | select.POLLHUP)
        while True:
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise FacialFrameWaitTimeout('Facial camera frame timed out')
            timeout_ms = max(1, math.ceil(min(remaining, 2147483.) * 1000))
            if self._ready(poll, timeout_ms):
                sample = self._latest_ready_frame(poll)
                if sample is not None:
                    return sample

    def close(self):
        try:
            self._cleanup.close()
        finally:
            self.maps.clear()
            self.streaming = False
            self.fd = None

    def __enter__(self):return self
    def __exit__(self,*_):self.close()
