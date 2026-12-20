"""Read-only facial runtime snapshots; no camera data is sent to clients."""
import time
from .eye_diagnostics import EyeDiagnosticsServer

class FacialDiagnosticsServer(EyeDiagnosticsServer):
    def __init__(self,*,directory=None):
        super().__init__(directory=directory)
        self.path=self.directory/'face-diagnostics.sock'

    def update(self,runtime):
        facial_input_status = getattr(runtime,'facial_input_status',None)
        self._publish_snapshot({
            'facial_input':facial_input_status() if callable(facial_input_status) else None,
            'schema':1,
            'module':'face',
            'numeric_backend':getattr(getattr(runtime,'tracker',None),'numeric_backend','python'),
            'inference_backend':getattr(getattr(runtime,'tracker',None),'inference_backend','python'),
            'effective_packing':'swap-halves' if runtime.swap_halves else 'native',
            'stream_start_exchange':getattr(runtime.capture,'stream_start_exchange',None),
            'snapshot_monotonic_ns':time.monotonic_ns(),
            'runtime_state':runtime.state.value,
            'frames_published':runtime.frames_published,
            'hosted_feed_errors':getattr(runtime,'hosted_feed_errors',0),
            'last_hosted_feed_error':getattr(runtime,'last_hosted_feed_error',None),
            'input_publication_errors':getattr(runtime,'input_publication_errors',0),
            'last_input_publication_error':getattr(runtime,'last_input_publication_error',None),
            'dual_presence_samples':runtime.dual_presence_samples,
            'dual_presence_above_threshold':runtime.dual_presence_above_threshold,
            'dual_expression_gate_frames':runtime.dual_expression_gate_frames,
            'pixel_changes':runtime.pixel_changes,
            'frame_wait_timeouts':runtime.frame_wait_timeouts,
            'consecutive_wait_timeouts':runtime.consecutive_wait_timeouts,
            'short_frames':getattr(runtime.capture,'short_frames',None),
            'damaged_frames':getattr(runtime.capture,'damaged_frames',None),
            'missing_driver_frames':getattr(runtime.capture,'missing_driver_frames',None),
            'superseded_frames':getattr(runtime.capture,'superseded_frames',None),
            'driver_frame_age_ms':getattr(runtime.capture,'driver_frame_age_ms',None),
            'driver_sequence_discontinuities':getattr(runtime.capture,'driver_sequence_discontinuities',None),
            'mean_tracker_processing_ms':(runtime.processing_total_ns / runtime.processing_samples / 1e6
                                          if runtime.processing_samples else None),
            'capture_to_output_samples':runtime.capture_to_output_samples,
            'mean_capture_to_output_ms':(runtime.capture_to_output_total_ns / runtime.capture_to_output_samples / 1e6
                                         if runtime.capture_to_output_samples else None),
            'captures_over_frame_interval':(runtime.over_frame_interval
                                            if runtime.camera_reported_fps and runtime.capture_to_output_samples else None),
            'camera_reported_fps':runtime.camera_reported_fps,
            'host_capture_interval_ns':runtime.capture_interval_ns,
            'last_frame_monotonic_ns':runtime.last_frame_monotonic_ns,
            'error_type':type(runtime.last_error).__name__ if runtime.last_error is not None else None,
            'failure_stage':runtime.last_failure_stage,
        })
