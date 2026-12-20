"""Explicit facial capture-to-output lifecycle; hardware behavior unverified.

The caller supplies the packing mode and the timestamp mapping. No device is
opened on import, no reconnect occurs implicitly, and a failure closes capture.
The native bridge's existing freshness timeout governs any last published frame.
"""
from enum import Enum
import time
import sys
from .frames import publish
from .lip_capture import FacialCapture, FacialFrame
from .lip_capture import FacialCaptureError, FacialFrameWaitTimeout
from .lip_postprocess import PRESENCE_THRESHOLD
from .lip_tracker import LipTracker, LipTrackerDual, LipTrackerV1, _int32

TRACKER_TYPES = {1: LipTrackerV1, 2: LipTracker, "both": LipTrackerDual}

class FacialRuntimeState(str,Enum):
    RUNNING='running'
    FAILED='failed'
    CLOSED='closed'

class FacialCameraOpenError(FacialCaptureError):
    """Opening or negotiating the selected camera failed."""

class FacialPackingQueryError(RuntimeError):
    """A mode query failed; its device-side outcome must not be retried implicitly."""

class FacialRuntime:
    def __init__(self,capture,tracker,*,swap_halves,publisher=publish,publish_preview=False):
        if type(swap_halves) is not bool:raise ValueError('Explicit camera packing mode is required')
        if type(publish_preview) is not bool:raise ValueError('Preview selection must be boolean')
        if not callable(publisher):raise TypeError('Publisher must be callable')
        self.capture=capture;self.tracker=tracker;self.swap_halves=swap_halves
        self.publisher=publisher;self.state=FacialRuntimeState.RUNNING
        self.publish_preview=publish_preview
        self.frame_wait_timeouts = 0
        self.consecutive_wait_timeouts = 0
        self.dual_presence_samples = 0
        self.dual_presence_above_threshold = 0
        self.dual_expression_gate_frames = 0
        self.pixel_changes = 0
        self._previous_pixels = None
        self.processing_samples = 0
        self.processing_total_ns = 0
        self.capture_to_output_samples = 0
        self.capture_to_output_total_ns = 0
        self.over_frame_interval = 0
        self.frames_published=0;self.last_error=None;self.last_failure_stage=None
        self.source_frame_counter=0
        self.camera_reported_fps=None
        self.last_capture_ns=None
        self.capture_interval_ns=None
        self.last_frame_monotonic_ns=None;self.diagnostics_server=None
        self._owned_publisher=None
        self._startup_record=None
        self.hosted_facial=None
        self.input_publisher=None
        self.hosted_feed_errors=0;self.last_hosted_feed_error=None
        self.input_publication_errors=0;self.last_input_publication_error=None

    def _validate_input_hook(self):
        if self.state!=FacialRuntimeState.RUNNING:raise RuntimeError('Facial runtime is not running')
        if not all(callable(getattr(self.tracker,name,None)) for name in ('predict_image','process_raw')):
            raise TypeError('Shared facial input requires predict_image and process_raw tracker methods')

    def attach_hosted_facial(self,engine):
        """Attach externally owned numerical modules without opening a device."""
        if self.state!=FacialRuntimeState.RUNNING:raise RuntimeError('Facial runtime is not running')
        if engine is not None:
            if not callable(getattr(engine,'feed',None)):raise TypeError('Hosted facial modules require a feed method')
            self._validate_input_hook()
        self.hosted_facial=engine

    def attach_input_publisher(self,publisher):
        """Attach an externally owned sink for immutable camera/model inputs."""
        if self.state!=FacialRuntimeState.RUNNING:raise RuntimeError('Facial runtime is not running')
        if publisher is not None:
            if not callable(publisher):raise TypeError('Facial input publisher must be callable')
            self._validate_input_hook()
        self.input_publisher=publisher

    def _feed_input(self,sink,image,raw,*,timestamp_ms,published_ns,hosted):
        # The continuous frame has already been published. A consumer failure
        # must not reopen capture, repeat inference, or advance its history twice.
        counter='hosted_feed_errors' if hosted else 'input_publication_errors'
        last='last_hosted_feed_error' if hosted else 'last_input_publication_error'
        try:
            sink(image,raw,timestamp_ms=timestamp_ms,published_ns=published_ns)
        except Exception as error:
            message=f'{type(error).__name__}: {error}'[:512]
            setattr(self,counter,getattr(self,counter)+1)
            if getattr(self,last) is None:
                try:
                    print(f'Facial {"hosted processing" if hosted else "input publication"} failed: {message}',
                          file=sys.stderr,flush=True)
                except (OSError,ValueError):pass  # A closed log stream does not own capture either.
            setattr(self,last,message)
        else:
            setattr(self,last,None)

    def take_output_lease(self):
        """Transfer this runtime's SDK writer lease to its recovery supervisor."""
        owner = self._owned_publisher
        self._owned_publisher = None
        return owner

    def _retire_startup(self):
        record = self._startup_record
        self._startup_record = None
        if record is not None:
            record.close()

    def _close_output(self):
        self._previous_pixels = None
        # Capture owns neither the hosted modules nor an external input server.
        self.hosted_facial=None;self.input_publisher=None
        owner=self._owned_publisher;self._owned_publisher=None
        if owner is not None:owner.close()

    def enable_diagnostics(self,*,directory=None):
        """Start an opt-in same-user, read-only status socket."""
        if self.state!=FacialRuntimeState.RUNNING:raise RuntimeError('Facial runtime is not running')
        if self.diagnostics_server is not None:raise RuntimeError('Diagnostics already enabled')
        from .lip_diagnostics import FacialDiagnosticsServer
        read_fps=getattr(self.capture,"reported_fps",None)
        if read_fps is not None:self.camera_reported_fps=read_fps()
        server=FacialDiagnosticsServer(directory=directory)
        server.update(self);server.start();self.diagnostics_server=server
        return server

    def _refresh_diagnostics(self):
        if self.diagnostics_server is not None:self.diagnostics_server.update(self)

    @classmethod
    def open(cls,candidate,*,swap_halves,assets=None,backend=None,publisher=publish,version=2,publish_preview=False,
             capture_backend='opencv',capture_timeout=1.,enable_facial_stream=False,configure_facial_sensor=False,
             tracker=None):
        """Open capture, optionally retaining a closed runtime's predictor.

        A retained tracker belongs to the same logical prediction stream. Its
        loaded model and numerical histories survive capture replacement; it
        must not be used concurrently by another runtime. Camera metadata,
        packing negotiation, output ownership and diagnostics belong to this
        new capture. ``assets`` is used only when constructing a new tracker.
        """
        query_mode=isinstance(swap_halves,str) and swap_halves=='query-uvc'
        if type(swap_halves) is not bool and not query_mode:raise ValueError('Explicit camera packing mode is required')
        if (enable_facial_stream or configure_facial_sensor) and capture_backend!='v4l2':raise ValueError('Facial stream activation requires V4L2')
        if query_mode and capture_backend!='v4l2':raise ValueError('UVC packing query requires direct V4L2 capture')
        if not callable(publisher):raise TypeError('Publisher must be callable')
        if type(publish_preview) is not bool:raise ValueError('Preview selection must be boolean')
        if (type(version) is not int or version not in (1,2)) and version!='both':raise ValueError('Select lip API version 1, 2 or both')
        if capture_backend not in ('opencv','v4l2'):raise ValueError('Unknown facial capture backend')
        if capture_backend=='v4l2' and backend is not None:raise ValueError('OpenCV backend cannot be used with direct V4L2')
        tracker_type = TRACKER_TYPES[version]
        # Load or validate prediction before acquiring an output lease/device.
        # These classes inherit from one another, so isinstance would accept a
        # different SDK output mode (for example v1 as a v2 tracker).
        if tracker is None:tracker=tracker_type(assets)
        elif type(tracker) is not tracker_type:
            raise ValueError('Retained facial tracker does not match the selected SDK version')
        from .frame_lease import FrameLease
        outputs = ('lip-v1','lip') if version == 'both' else ('lip-v1',) if version == 1 else ('lip',)
        owner=None;capture=None
        try:
            if publisher is publish:
                owner=FrameLease(outputs)
                publisher=owner
            elif isinstance(publisher, FrameLease) and (publisher.closed or not set(outputs).issubset(publisher.names)):
                raise ValueError('Facial writer does not own all selected SDK outputs')
            try:
                if capture_backend=='v4l2':
                    from .lip_v4l2 import FacialV4L2Capture
                    options={}
                    if configure_facial_sensor:options['configure_facial_sensor']=True
                    if enable_facial_stream:options['enable_facial_stream']=True
                    if query_mode:
                        from .uvc_backend import uvc_backend
                        if uvc_backend()=='rust':options['query_facial_packing']=True
                        else:
                            def probe(fd):
                                from .lip_uvc import query_candidate_packing
                                try:return query_candidate_packing(candidate,fd)
                                except Exception as error:raise FacialPackingQueryError(f'Camera packing query failed: {error}') from error
                            options['packing_query']=probe
                    capture=FacialV4L2Capture(candidate,timeout=capture_timeout,**options)
                    if query_mode:swap_halves=capture.detected_swap_halves
                else:capture=FacialCapture(candidate,backend=backend)
            except (OSError,FacialCaptureError) as error:
                raise FacialCameraOpenError(f'Could not open or configure facial camera: {error}') from error
            runtime=cls(capture,tracker,swap_halves=swap_halves,publisher=publisher,publish_preview=publish_preview)
            runtime._owned_publisher=owner
            if isinstance(publisher, FrameLease):
                from .facial_readiness import announce_facial_camera
                runtime._startup_record = announce_facial_camera(publisher.directory, version)
            return runtime
        except BaseException:
            try:
                if capture is not None:capture.close()
            finally:
                if owner is not None:owner.close()
            raise

    def step(self,*,timestamp_ms):
        """Capture and publish one frame with an explicit SDK timestamp.

        This is a synchronous call; OpenCV read latency is not yet bounded.
        A 32-bit sequence wraps to the source SDK's signed representation.
        """
        if self.state!=FacialRuntimeState.RUNNING:raise RuntimeError('Facial runtime is not running')
        _int32(timestamp_ms,'timestamp_ms')
        return self._step(timestamp_ms)

    def step_host_monotonic(self):
        """Use capture-completion monotonic milliseconds, wrapped to int32.

        This is a Linux policy, not a verified reproduction of camera timing.
        """
        if self.state!=FacialRuntimeState.RUNNING:raise RuntimeError('Facial runtime is not running')
        return self._step(None)

    def step_device_monotonic(self):
        """Use a V4L2 timestamp only when the driver declares monotonic time."""
        if self.state!=FacialRuntimeState.RUNNING:raise RuntimeError('Facial runtime is not running')
        return self._step(None,device_timestamp=True)

    def _step(self,timestamp_ms,*,device_timestamp=False):
        stage='capture'
        try:
            capture=self.capture.read()
            self.consecutive_wait_timeouts = 0
            if self.diagnostics_server is not None:
                arrival=capture.host_monotonic_ns
                self.capture_interval_ns=(arrival-self.last_capture_ns if self.last_capture_ns is not None
                                          and arrival>=self.last_capture_ns else None)
                self.last_capture_ns=arrival
            stage='processing'
            if timestamp_ms is None:
                ns=capture.device_monotonic_ns if device_timestamp else capture.host_monotonic_ns
                if type(ns) is not int or ns<0:
                    raise ValueError('No valid driver monotonic timestamp' if device_timestamp else 'Invalid host capture timestamp')
                wrapped=(ns//1_000_000)&0xffffffff
                timestamp_ms=wrapped if wrapped<2**31 else wrapped-2**32
            sequence=capture.sequence
            if type(sequence) is not int or not 0<=sequence<=0xffffffff:raise ValueError('Invalid capture sequence')
            from .lip_camera import source_lip_metadata
            signed_sequence,timestamp_ms=source_lip_metadata(self.source_frame_counter,timestamp_ms)
            self.source_frame_counter=signed_sequence&0xffffffff
            processing_start = time.monotonic_ns() if self.diagnostics_server is not None else None
            hosted=self.hosted_facial;input_publisher=self.input_publisher
            packed=raw=None
            if hosted is not None or input_publisher is not None:
                if isinstance(capture,FacialFrame):
                    packed=capture.packed_pixels(swap_halves=self.swap_halves)
                else:
                    from .lip_camera import pack_camera_frame
                    packed=pack_camera_frame(capture.array(),swap_halves=self.swap_halves).tobytes()
                import numpy as np
                image=np.frombuffer(packed,dtype=np.uint8).reshape(400,800)
                raw=tuple(float(value) for value in self.tracker.predict_image(image))
                frame=self.tracker.process_raw(raw,frame_sequence=signed_sequence,timestamp_ms=timestamp_ms)
            else:
                frame=self.tracker.process_capture(capture,swap_halves=self.swap_halves,
                    frame_sequence=signed_sequence,timestamp_ms=timestamp_ms)
            if processing_start is not None:
                self.processing_total_ns += time.monotonic_ns() - processing_start
                self.processing_samples += 1
            preview=None
            if self.publish_preview:
                if packed is not None:
                    preview=packed
                elif isinstance(capture,FacialFrame):
                    preview=capture.packed_pixels(swap_halves=self.swap_halves)
                else:
                    from .lip_camera import pack_camera_frame
                    preview=pack_camera_frame(capture.array(),swap_halves=self.swap_halves).tobytes()
            stage='publication'
            for output in frame if isinstance(frame,tuple) else (frame,):
                if preview is None:self.publisher(output)
                else:self.publisher(output,preview=preview)
            published_ns = time.monotonic_ns()
            if self.diagnostics_server is not None and isinstance(capture, FacialFrame):
                elapsed_ns = published_ns - capture.host_monotonic_ns
                if elapsed_ns >= 0:
                    self.capture_to_output_samples += 1
                    self.capture_to_output_total_ns += elapsed_ns
                    if self.camera_reported_fps and elapsed_ns * self.camera_reported_fps > 1e9:
                        self.over_frame_interval += 1
                if self._previous_pixels is not None and self._previous_pixels != capture.pixels:
                    self.pixel_changes += 1
                self._previous_pixels = capture.pixels
            if self.diagnostics_server is not None:
                score = getattr(self.tracker, 'last_presence_score', None)
                if score is not None:
                    self.dual_presence_samples += 1
                    self.dual_presence_above_threshold += int(score >= PRESENCE_THRESHOLD)
                    self.dual_expression_gate_frames += int(self.tracker.postprocessor.expressions_active)
            self.frames_published+=1
            self.last_frame_monotonic_ns = published_ns
            if hosted is not None:
                self._feed_input(hosted.feed,packed,raw,timestamp_ms=timestamp_ms,
                                 published_ns=published_ns,hosted=True)
            if input_publisher is not None:
                self._feed_input(input_publisher,packed,raw,timestamp_ms=timestamp_ms,
                                 published_ns=published_ns,hosted=False)
            if self._startup_record is not None:
                self._retire_startup()
            return frame
        except BaseException as error:
            if stage == 'capture' and isinstance(error, FacialFrameWaitTimeout):
                self.frame_wait_timeouts += 1
                self.consecutive_wait_timeouts += 1
                # The capture descriptor and queued buffers remain usable.
                # A launcher with reconnect enabled may choose to reopen it.
                raise
            self.last_error=error;self.last_failure_stage=stage;self.state=FacialRuntimeState.FAILED
            for cleanup in (self._retire_startup, self.capture.close, self._close_output):
                try:cleanup()
                except Exception:pass  # Preserve the capture/processing failure.
            raise
        finally:self._refresh_diagnostics()

    def close(self):
        if self.state==FacialRuntimeState.CLOSED:return
        try:
            try:self._retire_startup()
            finally:self.capture.close()
        finally:
            self.state=FacialRuntimeState.CLOSED
            try:self._close_output()
            finally:
                self._refresh_diagnostics()
                if self.diagnostics_server is not None:self.diagnostics_server.close();self.diagnostics_server=None
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
