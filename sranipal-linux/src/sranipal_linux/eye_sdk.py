"""Source-bound expression projection for VRCFT's SRanipal SDK 1.3.2.0.

The consumer DLL is a separate artifact from the supplied runtime 1.3.1.1.
Gaze, pupil data and validity are supplied by the caller, never estimated here.
"""
import math
import ctypes as C
from .frames import EyeDataV2, validate_frame
from .eye_tracker import EyeExpressionResult

def project_expressions(result, measured_frame, *, backend="python"):
    """Copy a synchronized measured frame and apply observed SDK assignments.

    Preserve the source's counterintuitive byte-zero assignment verbatim.
    Do not derive gaze validity or reinterpret that byte as user presence.
    """
    if backend == "rust":
        from .rust_eye_sdk import project_expressions as project_native
        return project_native(result, measured_frame)
    if backend != "python":
        raise ValueError("Unknown eye SDK projection backend")
    if not isinstance(result,EyeExpressionResult) or not isinstance(measured_frame,EyeDataV2):
        raise TypeError('Supply an expression result and measured EyeDataV2 frame')
    validate_frame(measured_frame)
    if (measured_frame.frame_sequence,measured_frame.timestamp)!=(result.frame_sequence,result.timestamp_ms):
        raise ValueError('Expression and measured gaze frame metadata must match')
    validity=(bool(measured_frame.verbose.left.validity&1),bool(measured_frame.verbose.right.validity&1))
    if validity!=(result.left_origin_valid,result.right_origin_valid):
        raise ValueError('Origin validity must match the flags used by expression processing')
    values=tuple(C.c_float(x).value for x in result.processed)
    if len(values)!=30 or not all(math.isfinite(x) for x in values):
        raise ValueError('Supply 30 finite postprocessed expression values')
    frame=EyeDataV2.from_buffer_copy(bytes(measured_frame))
    apply_expression_values(frame, values)
    validate_frame(frame)
    return frame


def apply_expression_values(frame, values):
    """Assign the SDK-visible fields from a validated v2 predictor output."""
    frame.no_user=int(values[0]>0)
    frame.verbose.left.openness=values[2]
    frame.verbose.right.openness=values[3]
    frame.left_expression.wide=values[4]
    frame.right_expression.wide=values[5]
    frame.left_expression.squeeze=values[6]
    frame.right_expression.squeeze=values[7]
    frame.left_expression.frown=values[8]
    frame.right_expression.frown=values[9]
