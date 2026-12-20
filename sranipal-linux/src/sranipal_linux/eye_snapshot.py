"""Coherent eye SDK v2 frames for the registered host connection."""
import struct
import time

from .frames import EyeDataV2, Verbose
from .live_readout import LiveFrameError, publication_is_fresh, read_live_frame


def latest_file(since):
    try:
        frame = read_live_frame('eye', include_auxiliary=True)
    except (LiveFrameError, OSError):
        return None
    return frame if frame is not None and frame.published_monotonic_ns >= since else None


def hosted_body(snapshot):
    # A running predictor may be consuming an older queued camera input.
    # Derive the entire publication from that input, including its preview.
    camera = snapshot if snapshot.kind == 11 else snapshot.camera_input
    image, sequence, timestamp, verbose = camera.fields
    frame = EyeDataV2(frame_sequence=struct.unpack('<i', sequence)[0],
                      timestamp=struct.unpack('<i', timestamp)[0],
                      verbose=Verbose.from_buffer_copy(verbose))
    prediction = b''
    if snapshot.kind == 14:
        from .eye_sdk import apply_expression_values
        prediction = snapshot.fields[0]
        apply_expression_values(frame, struct.unpack('<30f', prediction))
    # The v2 preview ABI has a fixed offset for pixels. Its legacy predictor
    # slots are unused by this v2-only request.
    auxiliary = verbose + bytes(24) + image + prediction if image else verbose
    return bytes(frame) + auxiliary


def current_body(engine, kind):
    snapshot = engine.read(kind)
    now = time.monotonic_ns()
    if snapshot is None or not publication_is_fresh(snapshot.published_monotonic_ns, now):
        return None
    if kind == 14 and not publication_is_fresh(snapshot.camera_input.published_monotonic_ns, now):
        return None
    return snapshot.sdk_v2_body
