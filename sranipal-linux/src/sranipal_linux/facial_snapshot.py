"""Coherent Lip v2 weights and optional preview for a registered SDK client."""
import struct
import time

from .live_readout import LiveFrameError, publication_is_fresh, read_live_frame


def _latest(directory):
    try:
        return read_live_frame('lip', directory=directory, include_auxiliary=True)
    except (LiveFrameError, OSError):
        return None


class FacialSnapshot:
    """Keep one prediction history per camera/link generation."""
    def __init__(self):
        self._reset(None)

    def _reset(self, generation):
        self.generation = generation
        self.continuous = None
        self.seen = None
        self.body = None
        self.stamp = None

    def read(self, directory, generation, predictor):
        if self.generation != generation:
            self._reset(generation)
        now = time.monotonic_ns()
        if predictor is None or not publication_is_fresh(predictor.published_monotonic_ns, now):
            return None
        if predictor.identity != self.seen:
            self.seen = predictor.identity
            weights, image, sequence, timestamp = predictor.fields
            if self.continuous is not False:
                frame = _latest(directory)
                if (frame is not None and frame.data.time == struct.unpack('<i', timestamp)[0]
                        and (frame.auxiliary is None or frame.auxiliary == image)):
                    # Preserve the continuous producer's warm prediction history
                    # when its file corresponds to this authenticated camera input.
                    self.continuous = True
                    self.body = bytes(frame.data) + (frame.auxiliary or b'')
                    self.stamp = frame.published_monotonic_ns
                elif frame is None or not publication_is_fresh(self.stamp, now):
                    # An unavailable or persistently mismatched publisher must
                    # not mask fresh output from the registered predictor.
                    self.continuous = False
            if self.continuous is not True:
                # A raw-only producer supplies all fields through the linked
                # predictor. Stay on that history until a new camera or link.
                self.continuous = False
                self.body = sequence + timestamp + weights + image
                self.stamp = predictor.published_monotonic_ns
        return self.body if publication_is_fresh(self.stamp, time.monotonic_ns()) else None


def file_snapshot(directory):
    frame = _latest(directory)
    return bytes(frame.data) + (frame.auxiliary or b'') if frame is not None else None
