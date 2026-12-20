"""Native image acquisition with independently selected native UVC controls."""
from contextlib import ExitStack
import ctypes as C
from functools import lru_cache
import fcntl
import math
import mmap
import os
import select
import struct
import threading
import time
import weakref
from .lip_v4l2 import FacialV4L2Capture
from .lip_capture import FacialCaptureError,FacialFrameWaitTimeout,FacialFrame
from .lip_discovery import FacialCameraCandidate,FacialCameraChanged
from .lip_uvc import FacialSensorControlError
from .rust_library import default_library
from .rust_usb_io import Response

@lru_cache(maxsize=4)
def _library(path):
    lib=C.CDLL(path)
    lib.srl_v4l2_abi_version.argtypes=[];lib.srl_v4l2_abi_version.restype=C.c_uint32
    if lib.srl_v4l2_abi_version()!=1:raise RuntimeError('Unsupported native V4L2 ABI')
    for name,args in {
        'srl_v4l2_open':[C.c_void_p,C.c_size_t,C.POINTER(Response)],
        'srl_v4l2_call':[C.c_uint64,C.c_uint32,C.c_double,C.c_void_p,C.c_size_t,C.POINTER(Response)],
        'srl_v4l2_close':[C.c_uint64,C.POINTER(Response)],
    }.items():
        fn=getattr(lib,name);fn.argtypes=args;fn.restype=C.c_int32
    return lib
def library():return _library(str(default_library()))
def _status(status,response):
    if not status:return
    if status in (1,10):raise ValueError('Invalid native V4L2 argument or camera capabilities')
    if status==12:raise OSError(response.errno,'Native V4L2 operation failed')
    if status==14:raise FacialCameraChanged('Opened facial camera identity changed since discovery')
    if status in (15,16,17):
        from .lip_runtime import FacialPackingQueryError
        error=(FacialPackingQueryError if status==17 else FacialSensorControlError)(
            f'Native facial {"packing query" if status==17 else "sensor control"} failed (status {status}, errno {response.errno})')
        if response.errno:raise error from OSError(response.errno,'Native UVC operation failed')
        raise error
    if status==20:raise FacialFrameWaitTimeout('Facial camera frame timed out')
    if status in (5,11):raise FacialCaptureError('Facial camera is closed or not in the required capture state')
    if status==13:raise FacialCaptureError('Camera returned invalid format, frame metadata, or poll status')
    raise FacialCaptureError(f'Native V4L2 failure: {status}')
def _close(lib,handle):
    response=Response();status=lib.srl_v4l2_close(handle,C.byref(response));return status,response
def _close_stack(owner,cleanup):
    with owner.lock:cleanup.close()

class _Owner:
    def __init__(self,candidate,*,native_controls=False):
        fields=(candidate.node,candidate.sysfs_device,candidate.usb_id or '',candidate.name,
                str(candidate.video_index) if candidate.video_index is not None else '-',
                candidate.usb_serial.hex() if candidate.usb_serial is not None else '-', '/sys')
        if any(not isinstance(field,str) or '\0' in field for field in fields):raise ValueError('Invalid camera identity')
        raw='\0'.join(fields).encode('utf-8');self.lib=library();self.lock=threading.RLock()
        if native_controls:
            from .rust_uvc import configure
            configure(self.lib)
        response=Response();_status(self.lib.srl_v4l2_open(C.c_char_p(raw),len(raw),C.byref(response)),response)
        self.handle=response.value;self.finalizer=weakref.finalize(self,_close,self.lib,self.handle)
    def call(self,op,timeout=0.0):
        with self.lock:
            if not self.finalizer.alive:raise FacialCaptureError('Facial camera is closed')
            capacity={0:80,4:320032,8:96}.get(op,0);output=C.create_string_buffer(capacity);response=Response()
            _status(self.lib.srl_v4l2_call(self.handle,op,timeout,output,capacity,C.byref(response)),response)
            if response.written!=capacity:raise FacialCaptureError('Invalid native V4L2 response length')
            return response,output.raw
    def start_facial(self,flags):
        with self.lock:
            if not self.finalizer.alive:raise FacialCaptureError('Facial camera is closed')
            response=Response()
            _status(self.lib.srl_v4l2_start_facial(self.handle,flags,C.byref(response)),response)
    def close(self):
        with self.lock:
            if self.finalizer.alive:
                status,response=self.finalizer();_status(status,response)

class RustFacialV4L2Capture(FacialV4L2Capture):
    def __init__(self,candidate,*,timeout=1.,clock=time.monotonic,clock_ns=time.monotonic_ns,
                 opener=os.open,closer=os.close,ioctl=fcntl.ioctl,mapper=mmap.mmap,poller=select.poll,
                 packing_query=None,enable_facial_stream=False,configure_facial_sensor=False,io_backend=None,
                 query_facial_packing=False):
        if not isinstance(candidate,FacialCameraCandidate):raise TypeError('Select a discovered facial-camera candidate')
        if io_backend not in (None,'rust'):raise ValueError('Native capture requires rust backend')
        if isinstance(timeout,bool) or not isinstance(timeout,(int,float)) or not math.isfinite(timeout) or not 0<timeout<=86400:raise ValueError('Timeout must be positive, finite, and at most one day')
        if (clock,clock_ns,opener,closer,ioctl,mapper,poller)!=(time.monotonic,time.monotonic_ns,os.open,os.close,fcntl.ioctl,mmap.mmap,select.poll):raise ValueError('Native capture requires system clocks and I/O; use the Python backend for injected operations')
        if packing_query is not None and not callable(packing_query):raise TypeError('Expected packing query callable')
        if any(type(value) is not bool for value in (enable_facial_stream,configure_facial_sensor,query_facial_packing)):raise ValueError('Expected explicit sensor configuration booleans')
        from .uvc_backend import uvc_backend
        self.uvc_backend=uvc_backend()
        native_controls=self.uvc_backend=='rust'
        if native_controls and packing_query is not None:raise ValueError('Native controls require query_facial_packing, not a Python callback')
        if query_facial_packing and not native_controls:raise ValueError('Native packing requires SRANIPAL_LINUX_UVC=rust')
        self.io_backend='rust';self.timeout=float(timeout);self.detected_swap_halves=None;self.stream_start_exchange=None
        self._owner=_Owner(candidate,native_controls=native_controls);self._cached=(0,0,0,0,0,0,0,0,0,0,0,0,0,float('nan'))
        self.fd=None;self.sensor_diagnostics=None
        cleanup=ExitStack();cleanup.callback(self._owner.close)
        # The cleanup stack retains only owner/control objects, never this
        # capture, so finalization can stop the stream and release the sensor.
        self._finalizer=weakref.finalize(self,_close_stack,self._owner,cleanup)
        control=None
        try:
            with self._owner.lock:
                self.fd=self._owner.call(1)[0].value
                if native_controls:
                    flags=int(configure_facial_sensor)|(int(enable_facial_stream)<<1)|(int(query_facial_packing)<<2)
                    try:self._owner.start_facial(flags)
                    finally:
                        self.sensor_diagnostics=struct.unpack('<20I2Q',self._owner.call(8)[1])
                    s=self.sensor_diagnostics
                    if s[6]:self.detected_swap_halves=bool(s[7])
                    if s[8]:self.stream_start_exchange={'completion_marker_seen':s[9]==0x56,'last_marker':s[9],'write_calls':s[10],'read_calls':s[11]}
                    return
                if configure_facial_sensor:
                    from .lip_uvc import FacialStreamControl
                    control=FacialStreamControl(candidate,self.fd)
                    cleanup.callback(control.set_enabled,False,wait_for_reply=True)
                    cleanup.callback(control.release_sensor)
                    control.configure_sensor()
                if packing_query is not None:
                    mode=packing_query(self.fd)
                    if type(mode) is not bool:raise ValueError('Packing query did not return a mode')
                    self.detected_swap_halves=mode
                # Register before prepare so partial mmap/queue setup is retired
                # before the final sensor-release exchange.
                cleanup.callback(self._owner.call,6)
                self._owner.call(2)
                if enable_facial_stream and not configure_facial_sensor:
                    from .lip_uvc import FacialStreamControl
                    control=FacialStreamControl(candidate,self.fd)
                    cleanup.callback(control.set_enabled,False)
                    control.set_enabled(True)
                cleanup.callback(self._owner.call,5)
                self._owner.call(3)
                if configure_facial_sensor:
                    cleanup.callback(control.set_enabled,False,wait_for_reply=True)
                    self.stream_start_exchange=control.set_enabled(True,wait_for_reply=True)
        except BaseException as error:
            sensor_setup_started=configure_facial_sensor and (control is not None or
                (self.sensor_diagnostics is not None and self.sensor_diagnostics[2]>0))
            try:self.close()
            except Exception as cleanup_error:
                if sensor_setup_started and isinstance(error,Exception):raise FacialSensorControlError(f'Facial setup failed ({error}); cleanup failed: {cleanup_error}') from cleanup_error
            if sensor_setup_started and isinstance(error,(OSError,FacialCaptureError)):raise FacialSensorControlError(f'Facial capture failed after sensor setup began: {error}') from error
            raise
    def _snapshot(self):
        with self._owner.lock:
            if self._owner.finalizer.alive:self._cached=struct.unpack('<8I5Qd',self._owner.call(0)[1])
            return self._cached
    @property
    def streaming(self):return bool(self._snapshot()[1]) if self.fd is not None else False
    @property
    def stride(self):return self._snapshot()[2]
    @property
    def sequence(self):return self._snapshot()[4]
    @property
    def last_driver_sequence(self):
        s=self._snapshot();return s[6] if s[5] else None
    @property
    def damaged_frames(self):return self._snapshot()[8]
    @property
    def short_frames(self):return self._snapshot()[9]
    @property
    def missing_driver_frames(self):return self._snapshot()[10]
    @property
    def superseded_frames(self):return self._snapshot()[11]
    @property
    def driver_sequence_discontinuities(self):return self._snapshot()[12]
    @property
    def driver_frame_age_ms(self):
        age=self._snapshot()[13];return age if math.isfinite(age) else None
    def reported_fps(self):
        if self.fd is None:return None
        r,_=self._owner.call(7);return struct.unpack('<d',struct.pack('<Q',r.value))[0] if r.flags else None
    def read(self):
        with self._owner.lock:
            raw=self._owner.call(4,self.timeout)[1]
            seq,device,host,stamp,flags,source=struct.unpack_from('<IIQQII',raw)
            return FacialFrame(seq,host,raw[32:],device,stamp if flags&1 else None,{1:'end-of-frame',2:'start-of-exposure'}.get(source))
    def close(self):
        with self._owner.lock:
            try:
                try:self._snapshot()
                finally:self._finalizer()
            finally:self.fd=None
