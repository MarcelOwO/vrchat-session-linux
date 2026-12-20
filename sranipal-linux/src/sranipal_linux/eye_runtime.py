"""Experimental eye-event to SDK publication pipeline.

Matching frame numbers across the image and wearable streams is a hypothesis,
not a verified device invariant. The default follows the HTC image-buffer read.
This module does not open a device or start synchronization automatically.
"""
from collections import OrderedDict
from dataclasses import replace
from enum import Enum
import threading
import math
import time
from .tobii_wearable import DecodeError
from .eye_pipeline import EyePipeline, EyePredictionHistory
from .frames import publish
from .gaze_filter import camera_gaze_time
from .eye_mailbox import HtcMeasurementMailbox
from .rust_eye_predictor import RustEyePredictor

class EyeRuntimeState(str,Enum):
    RUNNING='running'
    FAILED='failed'
    CLOSED='closed'

DEFAULT_ASSOCIATION = "htc-buffer"

class EyeRuntime:
    def __init__(self,session,*,association=DEFAULT_ASSOCIATION,pipeline=None,publisher=publish,max_pending=16,
                 gaze_smoother=None,gaze_clock=None,publish_eye_image=False,
                 max_image_age=None,max_match_age=None,max_measurement_age=None,arrival_clock=time.monotonic):
        from .timed_eye_capture import ASSOCIATIONS
        if association not in ASSOCIATIONS:
            raise ValueError('Select an explicit image association policy')
        if association == 'wearable-only' and publish_eye_image:
            raise ValueError('Wearable-only acquisition does not supply eye images')
        if type(max_pending) is not int or not 1<=max_pending<=1024:
            raise ValueError('Invalid pending-frame limit')
        if not callable(publisher):raise TypeError('Publisher must be callable')
        if max_image_age is not None and (isinstance(max_image_age,bool) or
            not isinstance(max_image_age,(int,float)) or not math.isfinite(max_image_age) or max_image_age<=0):
            raise ValueError('Maximum image age must be finite and positive')
        if not callable(arrival_clock):raise TypeError('Arrival clock must be callable')
        if max_image_age is not None and association!='latest-image':
            raise ValueError('Image age limit requires latest-image association')
        if max_match_age is not None and (isinstance(max_match_age,bool) or
            not isinstance(max_match_age,(int,float)) or not math.isfinite(max_match_age) or max_match_age<=0):
            raise ValueError('Maximum match age must be finite and positive')
        if max_match_age is not None and association!='matching-frame-id':
            raise ValueError('Match age limit requires matching-frame-id association')
        if max_measurement_age is not None and (isinstance(max_measurement_age,bool) or
            not isinstance(max_measurement_age,(int,float)) or not math.isfinite(max_measurement_age) or max_measurement_age<=0):
            raise ValueError('Maximum measurement age must be finite and positive')
        if type(publish_eye_image) is not bool:raise ValueError('Eye image selection must be boolean')
        if (gaze_smoother is None)!=(gaze_clock is None) or (gaze_clock is not None and not callable(gaze_clock)):
            raise ValueError('Supply both a gaze smoother and a clock, or neither')
        if gaze_smoother is not None:
            from .gaze_filter import GazeSmoother
            if not isinstance(gaze_smoother,GazeSmoother):raise TypeError('Expected a GazeSmoother')
        self.session = session
        self.pipeline = pipeline
        if pipeline is None and association != 'wearable-only':
            self.pipeline = EyePipeline()
        self.gaze_smoother=gaze_smoother;self.gaze_clock=gaze_clock
        self._gaze_lock=threading.Lock()
        history = getattr(self.pipeline, 'prediction_history', None)
        self.prediction_history = history if isinstance(history, EyePredictionHistory) else EyePredictionHistory()
        self.hosted_eye_numeric_backend = 'rust' if isinstance(self.pipeline, RustEyePredictor) else None
        self.hosted_eye = None
        self._tracking_status = None
        self._mailbox_lock=threading.Lock();self._mailbox=HtcMeasurementMailbox()
        self._measurement_seen=False
        self.max_measurement_age=max_measurement_age;self._measurement_arrival=None
        self.association=association;self.latest_image=None
        self.max_image_age=max_image_age;self.arrival_clock=arrival_clock;self.latest_image_arrival=None
        self.max_match_age=max_match_age;self.expired_match_samples=0
        self.expired_image_samples=0
        self.latest_convergence=None
        self.rejected_image_events = 0
        self.last_image_decode_error = None
        self.rejected_wearable_samples = 0
        self.last_wearable_decode_error = None
        self.publisher=publisher;self.max_pending=max_pending
        self._owned_publisher=None
        self.publish_eye_image=publish_eye_image
        self.images=OrderedDict();self.measurements=OrderedDict();self.completed=OrderedDict()
        self.state=EyeRuntimeState.RUNNING;self.frames_published=0;self.last_error=None
        self.mismatched_image_pairs=0
        self.latest_foveated_record=None
        self.foveated_samples=0
        self.rejected_foveated_events = 0
        self.last_foveated_decode_error = None
        self.image_publications = {'zero_buffer': 0, 'changed_pair': 0, 'repeated_pair': 0}
        self.image_updates_by_eye = [0, 0]
        self.last_image_update_ns = [None, None]
        self._published_image_ids = [None, None]
        self.pixel_changes_by_eye = [0, 0]
        self._published_pixels = [None, None]
        self.last_publication=None
        self.image_pipeline_frames = 0
        self.image_pipeline_total_ns = 0
        self.last_image_pipeline_ns = None
        self.prediction_diagnostics = None
        self.prediction_trace = None

    @property
    def prediction_backend(self):
        if self.association == 'wearable-only':
            return None
        return 'rust' if isinstance(self.pipeline, RustEyePredictor) else 'python'

    def attach_hosted_eye(self, engine):
        """Bind an independent hosted processor without opening or controlling a device."""
        if self.state != EyeRuntimeState.RUNNING:
            raise RuntimeError('Eye runtime is not running')
        if engine is not None and any(not callable(getattr(engine, method, None))
                                      for method in ('feed', 'needs_raw', 'drain_status')):
            raise TypeError('Expected a hosted eye processor with feed, needs_raw and drain_status')
        self.hosted_eye = engine

    def enable_prediction_diagnostics(self, *, stream=None):
        """Observe prediction state without changing filtering or validity."""
        from .eye_prediction_diagnostics import EyePredictionDiagnostics
        if self.prediction_diagnostics is None:
            self.prediction_diagnostics = EyePredictionDiagnostics()
        if stream is not None:
            if self.prediction_trace is not None:
                raise RuntimeError('Prediction trace already configured')
            self.prediction_trace = stream

    def _remember(self,store,key,value):
        store.pop(key,None);store[key]=value
        while len(store)>self.max_pending:store.popitem(last=False)

    def _expire_matches(self,now):
        """Bound age by host arrival time, not an assumed device timestamp."""
        for store in (self.images,self.measurements,self.completed):
            for key,(value,arrival) in tuple(store.items()):
                arrivals = value.arrival_times if store is self.images and value.arrival_times else (arrival,)
                if any(not (0 <= now - stamp <= self.max_match_age) for stamp in arrivals):
                    del store[key]
                    if store is not self.completed:self.expired_match_samples+=1

    def activate_output(self):
        """Claim the default frame output before the session starts."""
        if self.state!=EyeRuntimeState.RUNNING:raise RuntimeError('Eye runtime is not running')
        if self.publisher is publish:
            from .frame_lease import FrameLease
            owner=FrameLease(('eye',), wearable_only=self.association == 'wearable-only')
            self._owned_publisher=owner;self.publisher=owner

    def _close_output(self):
        self._published_pixels = [None, None]
        owner=self._owned_publisher;self._owned_publisher=None
        if owner is not None:owner.close()

    def use_wearable_measurements(self):
        """A rejected image subscription leaves a valid wearable stream on this channel."""
        if self.frames_published or self.latest_image is not None or self.state != EyeRuntimeState.RUNNING:
            raise RuntimeError('Image availability must be resolved before publication')
        self.association = 'wearable-only'
        self.publish_eye_image = False
        self.pipeline = None
        self._tracking_status = None
        if self._owned_publisher is not None:
            self._owned_publisher.wearable_only = True

    def consume(self,packet):
        """Decode one event and publish at most one matching complete sample.

        Matching-ID mode drops image pairs whose IDs differ. Latest-image mode
        retains the most recent pair and processes it when a wearable sample
        arrives, approximating the original camera's independent image buffer.
        HTC buffer mode also publishes measurements before the first image.
        None of these modes establishes synchronized physical capture.
        """
        frames = self.consume_batch((packet,))
        return frames[0] if frames else None

    def consume_batch(self, packets):
        """Dispatch a poll's callbacks before the HTC camera worker stages its newest measurement."""
        if self.state != EyeRuntimeState.RUNNING:
            raise RuntimeError('Eye runtime is not running')
        try:
            if self.association != 'htc-buffer':
                return tuple(frame for packet in packets if (frame := self._consume_callback(packet)) is not None)
            latest = None
            for packet in packets:
                staged = self._consume_callback(packet)
                if staged is not None:
                    latest = staged
            if latest is None:
                return ()
            with self._mailbox_lock:
                self._mailbox.worker_step()
                _, measurement = self._mailbox.consume()
                self._measurement_seen = True
                self._measurement_arrival = latest[1]
            frame = self._publish(self.latest_image, measurement, measurement.source_frame)
            return () if frame is None else (frame,)
        except BaseException as error:
            self.last_error=error;self.state=EyeRuntimeState.FAILED
            self.images.clear();self.measurements.clear();self.completed.clear();self.latest_image=None;self.latest_image_arrival=None;self.latest_convergence=None;self.latest_foveated_record=None
            try:self.session.close()
            except Exception:pass
            try:self._close_output()
            except Exception:pass
            raise

    def _consume_callback(self, packet):
        if packet.message.opcode==0x509:
            try:
                self.latest_foveated_record = self.session.decode_event(packet)
            except DecodeError as error:
                self.rejected_foveated_events += 1
                self.last_foveated_decode_error = str(error)
                return None
            self.foveated_samples+=1
            return None
        opcode=packet.message.opcode
        if opcode in (0x508, 0x50b):
            if self.association == 'wearable-only':
                return None
            try:
                pair = self.session.decode_limited_pair(packet)
            except DecodeError as error:
                self.rejected_image_events += 1
                self.last_image_decode_error = str(error)
                return None
            if pair is None:return None
            if self.association!='matching-frame-id':
                self.latest_image=pair
                if self.max_image_age is not None:
                    self.latest_image_arrival=(min(pair.arrival_times) if pair.arrival_times is not None
                                               else self.arrival_clock())
                return None
            if not pair.same_frame:
                self.mismatched_image_pairs+=1;return None
        elif opcode==0x505:
            try:
                measurement = self.session.decode_timed_htc_sample(packet)
            except DecodeError as error:
                # USB framing already isolated this event from its neighbours.
                self.rejected_wearable_samples += 1
                self.last_wearable_decode_error = str(error)
                return None
        else:
            raise ValueError('Unsupported eye event stream')
        now = self.arrival_clock() if self.max_match_age is not None else None
        if now is not None:
            self._expire_matches(now)
            if not math.isfinite(now):
                self.expired_match_samples += 1
                return None
        if opcode in (0x508, 0x50b):
            sequence = pair.first.source_frame
            if sequence in self.completed:
                return None
            if now is not None:
                arrivals = pair.arrival_times or (now,)
                if any(not (0 <= now - stamp <= self.max_match_age) for stamp in arrivals):
                    self.expired_match_samples += 1
                    return None
            self._remember(self.images, sequence, (pair,now) if now is not None else pair)
        else:
            arrival=None
            if self.max_measurement_age is not None:
                arrival=now if now is not None else self.arrival_clock()
                if isinstance(arrival,bool) or not isinstance(arrival,(int,float)) or not math.isfinite(arrival):
                    raise ValueError('Arrival clock returned an invalid time')
            self.latest_convergence=measurement.convergence
            with self._mailbox_lock:
                self._mailbox.callback_sample(measurement)
                if self.association == 'htc-buffer':
                    return measurement, arrival
                self._mailbox.worker_step();self._mailbox.consume()
                self._measurement_seen=True
                self._measurement_arrival=arrival
            sequence=measurement.source_frame
            if self.association!='matching-frame-id':
                if self.latest_image is None and self.association=='latest-image':return None
                if self.max_image_age is not None:
                    now = self.arrival_clock()
                    arrivals = self.latest_image.arrival_times or (self.latest_image_arrival,)
                    if any(not (0 <= now - arrival <= self.max_image_age) for arrival in arrivals):
                        self.latest_image=None;self.latest_image_arrival=None
                        self.expired_image_samples+=1
                        return None
                return self._publish(self.latest_image,measurement,sequence)
            if sequence in self.completed:return None
            self._remember(self.measurements,sequence,(measurement,now) if now is not None else measurement)
        if sequence not in self.images or sequence not in self.measurements:return None
        pair=self.images.pop(sequence);measurement=self.measurements.pop(sequence)
        if now is not None:pair=pair[0];measurement=measurement[0]
        frame=self._publish(pair,measurement,sequence)
        self._remember(self.completed,sequence,(None,now) if now is not None else None)
        return frame

    def configure_tracking_status(self, sender, *, clock_ns=time.monotonic_ns, state=None, active_modules=None):
        """Attach an HTC status sender to this session before its first processed frame."""
        if self.association == 'wearable-only':
            raise ValueError('Predictor status requires an eye image stream')
        from .eye_status import PredictorStatusDispatch, PredictorStatusState
        if self._tracking_status is not None or getattr(self.pipeline, 'status_controller', None) is not None:
            raise RuntimeError('Eye tracking status already has a sender')
        if self.state != EyeRuntimeState.RUNNING or self.frames_published:
            raise RuntimeError('Configure tracking status before publishing eye frames')
        if state is None:
            state = PredictorStatusState()
        if not isinstance(state, PredictorStatusState):
            raise TypeError('Expected predictor status state')
        if active_modules is not None and not callable(active_modules):
            raise TypeError('Expected an active predictor lookup')
        self._tracking_status = PredictorStatusDispatch(sender, state, clock_ns, active_modules)

    def set_legacy_prediction_bypass(self, enabled):
        self.set_prediction_bypass(12, enabled)

    def set_prediction_bypass(self, kind, enabled):
        if kind not in (12,14):
            raise ValueError('Expected an eye prediction module')
        if type(enabled) is not bool:
            raise ValueError('Expected a Boolean prediction mode')
        if self.state != EyeRuntimeState.RUNNING or not self.publish_eye_image:
            raise RuntimeError('Eye predictor output is unavailable')
        if kind == 12:
            self.prediction_history.legacy_bypass = enabled
        else:
            self.prediction_history.v2_bypass = enabled

    def _publish(self,pair,measurement,sequence):
        self.activate_output()
        hosted = self.hosted_eye
        original_measurement = measurement
        gaze_time = None
        if self.gaze_clock is not None:
            gaze_time = self.gaze_clock()
        elif hosted is not None:
            gaze_time = camera_gaze_time(time.monotonic_ns())
        if self.gaze_smoother is not None:
            with self._gaze_lock:
                filtered=self.gaze_smoother.apply(measurement.verbose,gaze_time)
            measurement=replace(measurement,verbose_bytes=bytes(filtered))
        signed_sequence=sequence if sequence<2**31 else sequence-2**32
        packed = raw = None
        if self.association == 'wearable-only':
            from .frames import EyeDataV2, validate_frame
            frame = EyeDataV2()
            frame.frame_sequence = signed_sequence
            frame.timestamp = measurement.source_timestamp_div1000
            frame.verbose = measurement.verbose
            validate_frame(frame)
            self.publisher(frame)
        else:
            started = time.perf_counter_ns()
            frame, packed, raw = self._publish_with_image(pair, measurement, signed_sequence, hosted=hosted)
            self.last_image_pipeline_ns = time.perf_counter_ns() - started
            self.image_pipeline_total_ns += self.last_image_pipeline_ns
            self.image_pipeline_frames += 1
        published_ns = time.monotonic_ns()
        if hosted is not None:
            hosted.feed(original_measurement, packed, raw, sequence=signed_sequence,
                        timestamp_ms=original_measurement.source_timestamp_div1000,
                        gaze_time=gaze_time, published_ns=published_ns)
            # Only the producer owns the status transport. Draining while it
            # is disabled also prevents processed-event records accumulating.
            for legacy_values, v2_values, generation in hosted.drain_status():
                if self._tracking_status is not None:
                    kinds = frozenset(kind for kind, values in ((12, legacy_values), (14, v2_values))
                                      if values is not None)
                    self._tracking_status.publish(v2_values, legacy_values, scope=(kinds, generation))
        if pair is not None:
            self._record_published_images(pair, published_ns)
        elif self.association != 'wearable-only':
            self.image_publications['zero_buffer'] += 1
        clock = measurement.clock_metadata
        self.last_publication = {
            'association': self.association,
            'frame_sequence': signed_sequence,
            'sdk_timestamp_ms': measurement.source_timestamp_div1000,
            'tracking_improvement_fields_complete': (
                {26,27}.issubset(measurement.source_fields) if measurement.source_fields is not None else None
            ),
            'clock_offset_us': clock.offset_us if clock is not None else None,
            'wearable_source_timestamp': clock.source_timestamp if clock is not None else None,
            'wearable_adjusted_timestamp': clock.adjusted_timestamp if clock is not None else None,
            'images': [{'eye_id': image.eye_id, 'source_frame': image.source_frame,
                        'source_timestamp': image.source_timestamp} for image in ((pair.first,pair.second) if pair is not None else ())],
            'publication_complete_monotonic_ns': published_ns,
        }
        self.frames_published+=1
        return frame

    def _publish_with_image(self, pair, measurement, signed_sequence, *, hosted=None):
        result = None
        if pair is None:
            # EyeCameraDevice's static stereo buffer starts zero-filled on load.
            # The getter checks for a measurement before reading that buffer.
            import numpy as np
            packed=np.zeros((100,200),dtype=np.uint8)
        else:
            packed=pair.packed()
        native = None
        if isinstance(self.pipeline, RustEyePredictor):
            pixels = packed.tobytes()
            legacy_bypass = self.publish_eye_image and self.prediction_history.legacy_bypass
            v2_bypass = self.publish_eye_image and self.prediction_history.v2_bypass
            native = self.pipeline.predict(pixels, measurement, frame_sequence=signed_sequence,
                timestamp_ms=measurement.source_timestamp_div1000, legacy_bypass=legacy_bypass,
                v2_bypass=v2_bypass)
            frame, result = native.frame, native.result
            if self.publish_eye_image:
                self.prediction_history.legacy_values = native.legacy
            if self._tracking_status is not None and hosted is None:
                self._tracking_status.publish(None if v2_bypass else result.processed,
                    native.legacy if self.publish_eye_image and not legacy_bypass else None)
            if self.publish_eye_image:
                self.publisher(frame, eye_aux=native.auxiliary)
            else:
                self.publisher(frame)
        elif self.publish_eye_image:
            import struct
            history = self.prediction_history
            bypass = history.legacy_bypass
            v2_bypass = history.v2_bypass
            if (bypass or v2_bypass) and history.legacy_memory is None:
                # V1 shares the six normal outputs until the histories first diverge.
                history.legacy_memory = self.pipeline.tracker.postprocessor.memory.copy()
            options = dict(bypass=True, require_raw=not bypass) if v2_bypass else {}
            frame,result=self.pipeline.process_with_result(packed,measurement,frame_sequence=signed_sequence,
                                    timestamp_ms=measurement.source_timestamp_div1000,**options)
            if bypass:
                verbose = measurement.verbose
                history.legacy_values = (0., verbose.left.openness, verbose.right.openness, *history.legacy_values[3:])
            elif history.legacy_memory is not None:
                from .eye_numerics import process_legacy_memory
                values = process_legacy_memory(history.legacy_memory, result.raw,
                    result.left_origin_valid, result.right_origin_valid,
                    backend=getattr(self.pipeline.tracker, 'numeric_backend', 'python'))
                history.legacy_values = tuple(values)
            else:
                history.legacy_values = tuple(result.processed[:6])
            if self._tracking_status is not None and hosted is None:
                self._tracking_status.publish(None if v2_bypass else result.processed,
                                              None if bypass else history.legacy_values)
            auxiliary=measurement.verbose_bytes+struct.pack('<6f',*history.legacy_values)+packed.tobytes()+struct.pack('<30f',*result.processed)
            self.publisher(frame,eye_aux=auxiliary)
        elif self._tracking_status is not None:
            frame, result = self.pipeline.process_with_result(packed, measurement, frame_sequence=signed_sequence,
                                                             timestamp_ms=measurement.source_timestamp_div1000)
            if hosted is None:
                self._tracking_status.publish(result.processed, None)
            self.publisher(frame)
        elif (self.prediction_diagnostics is not None or hosted is not None) and type(self.pipeline) is EyePipeline:
            frame, result = self.pipeline.process_with_result(packed, measurement, frame_sequence=signed_sequence,
                                                              timestamp_ms=measurement.source_timestamp_div1000)
            self.publisher(frame)
        else:
            frame=self.pipeline.process(packed,measurement,frame_sequence=signed_sequence,
                                        timestamp_ms=measurement.source_timestamp_div1000)
            self.publisher(frame)
        if self.prediction_diagnostics is not None and result is not None:
            from .eye_tracker import EyeExpressionResult
            if isinstance(result, EyeExpressionResult):
                memory = native.memory if native is not None else self.pipeline.tracker.postprocessor.memory
                row = self.prediction_diagnostics.observe(
                    result, measurement.verbose, memory,
                    bypass=self.prediction_history.v2_bypass)
                if self.prediction_trace is not None:
                    import json
                    row = dict(row, image_sources=[
                        {'eye_id': image.eye_id, 'source_frame': image.source_frame,
                         'source_timestamp': image.source_timestamp}
                        for image in ((pair.first, pair.second) if pair is not None else ())])
                    self.prediction_trace.write(json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n')
        raw = None
        if hosted is not None and native is not None:
            # The hosted branch may have started while the publisher ran.
            raw = native.raw
            if raw is None and hosted.needs_raw():
                raw = self.pipeline.infer(pixels)
            return frame, pixels, raw
        if hosted is not None:
            from .eye_tracker import EyeExpressionResult
            if isinstance(result, EyeExpressionResult) and result.raw:
                raw = tuple(result.raw)
            if raw is None and hosted.needs_raw():
                # Both continuous predictors may be bypassed while a hosted
                # predictor still needs the CNN. Reuse the existing inference
                # cache; no numerical history is advanced by this extra path.
                raw = tuple(self.pipeline.tracker.infer(packed))
        return frame, packed.tobytes() if hosted is not None else None, raw

    def _record_published_images(self, pair, published_ns):
        changed = False
        for image in (pair.first, pair.second):
            previous = self._published_pixels[image.eye_id]
            if previous is not None and previous != image.pixels:
                self.pixel_changes_by_eye[image.eye_id] += 1
            self._published_pixels[image.eye_id] = image.pixels
            identity = (image.source_frame, image.source_timestamp)
            if self._published_image_ids[image.eye_id] != identity:
                self._published_image_ids[image.eye_id] = identity
                self.image_updates_by_eye[image.eye_id] += 1
                self.last_image_update_ns[image.eye_id] = published_ns
                changed = True
        self.image_publications['changed_pair' if changed else 'repeated_pair'] += 1

    def get_gaze_sensitivity(self):
        with self._gaze_lock:
            if self.state!=EyeRuntimeState.RUNNING or self.gaze_smoother is None:raise RuntimeError('Gaze filtering is unavailable')
            return self.gaze_smoother.sensitivity

    def is_user_calibration_needed(self):
        with self._mailbox_lock:
            if self.state!=EyeRuntimeState.RUNNING or not self._measurement_seen:
                raise RuntimeError('No eye measurement is available')
            if self.max_measurement_age is not None:
                now=self.arrival_clock()
                if (isinstance(now,bool) or not isinstance(now,(int,float)) or not math.isfinite(now) or
                    now<self._measurement_arrival or now-self._measurement_arrival>self.max_measurement_age):
                    raise RuntimeError('Eye measurement is stale or its age is unknown')
            return self._mailbox.is_user_calibration_needed()

    def set_gaze_sensitivity(self,value):
        with self._gaze_lock:
            if self.state!=EyeRuntimeState.RUNNING or self.gaze_smoother is None:raise RuntimeError('Gaze filtering is unavailable')
            self.gaze_smoother.set_sensitivity(value)

    def step(self,deadline):
        """Poll the session and consume its already-framed events."""
        if self.state!=EyeRuntimeState.RUNNING:raise RuntimeError('Eye runtime is not running')
        try:return self.consume_batch(self.session.poll(deadline))
        except BaseException as error:
            if self.state==EyeRuntimeState.RUNNING:
                self.last_error=error;self.state=EyeRuntimeState.FAILED
                self.images.clear();self.measurements.clear();self.completed.clear();self.latest_image=None;self.latest_image_arrival=None;self.latest_convergence=None;self.latest_foveated_record=None
                try:self.session.close()
                except Exception:pass
                try:self._close_output()
                except Exception:pass
            raise

    def close(self):
        if self.state==EyeRuntimeState.CLOSED:return
        try:self.session.close()
        finally:
            self.images.clear();self.measurements.clear();self.completed.clear();self.latest_image=None;self.latest_image_arrival=None;self.latest_convergence=None;self.latest_foveated_record=None
            self.state=EyeRuntimeState.CLOSED
            self._close_output()
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
