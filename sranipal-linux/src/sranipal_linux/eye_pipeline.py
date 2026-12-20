"""Compose explicitly associated measurements and images into SDK eye frames.

The caller supplies a packed 100x200 image and the HTC callback sample it has
associated with that image. This class does not infer clock correspondence or
open hardware. One instance owns one expression-history stream.
"""
from dataclasses import dataclass
from .eye_measurements import HtcCallbackSample,WearableVerboseSample
from .eye_tracker import EyeExpressionResult, EyeTracker
from .eye_sdk import project_expressions
from .frames import EyeDataV2, validate_frame
from .lip_tracker import _int32, _raw_values

@dataclass
class EyePredictionHistory:
    """Per-predictor state retained with the numerical pipeline, without device handles."""
    legacy_memory: bytearray | None = None
    legacy_values: tuple[float, ...] = (0.,)*6
    legacy_bypass: bool = False
    v2_bypass: bool = False

class EyePipeline:
    def __init__(self, assets=None, *, tracker=None, status_history=None,status_controller=None):
        if assets is not None and tracker is not None:
            raise ValueError('Supply assets or a tracker, not both')
        if status_controller is not None:
            from .eye_status import EyeStatusController
            if not isinstance(status_controller,EyeStatusController):raise TypeError('Expected EyeStatusController')
            if status_history is not None and status_history is not status_controller.scheduler.history:
                raise ValueError('Status controller and pipeline must share one history')
            status_history=status_controller.scheduler.history
        self.status_controller=status_controller
        self.tracker=tracker if tracker is not None else EyeTracker(assets)
        self.projection_backend = getattr(self.tracker, 'numeric_backend', 'python')
        if status_history is not None:
            from .eye_status import EyeStatusHistory
            if not isinstance(status_history,EyeStatusHistory):raise TypeError('Expected EyeStatusHistory')
        self.status_history=status_history
        self._last_outputs = (0.,)*30
        self.prediction_history = EyePredictionHistory()

    def process(self, image, measurement, *, frame_sequence, timestamp_ms):
        return self.process_with_result(image,measurement,frame_sequence=frame_sequence,timestamp_ms=timestamp_ms)[0]

    def process_with_result(self, image, measurement, *, frame_sequence, timestamp_ms, bypass=False, require_raw=False):
        """Return a final SDK frame for a caller-associated image/sample pair.

        Metadata is supplied explicitly because the original image and device
        clock relationship is not yet established. A failed projection restores
        numerical history, so malformed frames cannot poison the next sample.
        """
        return self._process_with_source(lambda:tuple(self.tracker.infer(image)),
            lambda **metadata:self.tracker.process_image(image,**metadata),measurement,
            frame_sequence=frame_sequence,timestamp_ms=timestamp_ms,bypass=bypass,require_raw=require_raw)

    def process_raw_with_result(self, raw, measurement, *, frame_sequence, timestamp_ms, bypass=False):
        """Project shared raw inference through this pipeline's private history.

        Supply five finite nonnegative values. ``None`` is allowed only while
        bypassing prediction and produces an empty raw result without changing
        numerical history, matching image bypass without ``require_raw``.
        """
        return self._process_with_source(lambda:tuple(float(value) for value in _raw_values(raw,5)),
            lambda **metadata:self.tracker.process_raw(raw,**metadata),measurement,
            frame_sequence=frame_sequence,timestamp_ms=timestamp_ms,bypass=bypass,require_raw=raw is not None)

    def _process_with_source(self, infer, process, measurement, *, frame_sequence, timestamp_ms, bypass, require_raw):
        if not isinstance(measurement,(HtcCallbackSample,WearableVerboseSample)):
            raise TypeError('Expected an HTC callback or wearable verbose sample')
        _int32(frame_sequence,'frame_sequence');_int32(timestamp_ms,'timestamp_ms')
        frame=EyeDataV2()
        frame.frame_sequence=frame_sequence;frame.timestamp=timestamp_ms
        frame.verbose=measurement.verbose
        validate_frame(frame)
        if bypass:
            raw = infer() if require_raw else ()
            output = (0., frame.verbose.left.openness, frame.verbose.right.openness, *self._last_outputs[3:])
            result = EyeExpressionResult(frame_sequence,timestamp_ms,bool(frame.verbose.left.validity&1),
                                         bool(frame.verbose.right.validity&1),raw,output)
            return project_expressions(result, frame, backend=self.projection_backend),result
        if self.status_controller is not None:self.status_controller.check_ready()
        state=self.tracker.postprocessor.memory
        before=bytes(state)
        try:
            result=process(frame_sequence=frame_sequence,
                timestamp_ms=timestamp_ms,
                left_origin_valid=bool(frame.verbose.left.validity&1),
                right_origin_valid=bool(frame.verbose.right.validity&1))
            projected=project_expressions(result, frame, backend=self.projection_backend)
            if self.status_history is not None:
                self.status_history.record(result.processed[0],result.processed[1])
        except BaseException:
            state[:]=before
            raise
        # A device-side attempt cannot be rolled back with numerical history.
        if self.status_controller is not None:self.status_controller.send_if_due()
        self._last_outputs = tuple(result.processed)
        return projected,result
