"""Bounded observations of the source-derived eye prediction branches.

These observations describe numerical processing, not physical eyelid position.
The caller supplies the measurement used for an actual expression result and
the 864-byte postprocessor state immediately after that result. No tracking
values, filter history, images or device state are changed here.
"""
from copy import deepcopy
import math
import struct

from .eye_tracker import EyeExpressionResult
from .frames import Verbose


_SIDES = ('left', 'right')


def _float32(value):
    return struct.unpack('<f', struct.pack('<f', value))[0]


def prediction_diagnostic_row(result, measured_verbose, memory, *, bypass=False):
    """Describe one completed prediction without retaining mutable inputs.

    ``mapping_branches`` describes the piecewise mapping before bilateral wide
    coupling and the low-openness guard. ``branches`` describes the final
    branch, including those overrides. In bypass mode raw inference can be
    absent and the numerical state has not advanced.
    """
    if not isinstance(result, EyeExpressionResult) or not isinstance(measured_verbose, Verbose):
        raise TypeError('Expected an expression result and its measured Verbose data')
    if type(bypass) is not bool:
        raise TypeError('Expected a Boolean bypass selection')
    state = bytes(memory)
    if len(state) != 0x360:
        raise ValueError('Expected 864 postprocessor state bytes')
    raw = [float(value) for value in result.raw]
    processed = [float(value) for value in result.processed]
    if len(processed) != 30 or len(raw) not in ((0, 5) if bypass else (5,)):
        raise ValueError('Expected 30 processed values and five raw values unless bypassed')
    if not all(math.isfinite(value) for value in raw + processed):
        raise ValueError('Prediction diagnostics require finite expression values')

    def integer(offset):
        # The numerical source compares these wrapping counters as signed ints.
        return struct.unpack_from('<i', state, offset)[0]

    def pair(offset):
        return dict(zip(_SIDES, struct.unpack_from('<2f', state, offset)))

    numerical = {
        'absence_flag': bool(state[0]),
        'absence_frames': integer(4),
        'presence_frames': integer(8),
        'baseline_update_frames': integer(0xc),
        'origin_invalid_frames': dict(zip(_SIDES, (integer(0x10), integer(0x14)))),
        'closed_valid_origin_frames': dict(zip(_SIDES, (integer(0x18), integer(0x1c)))),
        'minimum': pair(0x38),
        'baseline': pair(0x80),
        'peak': pair(0x48),
    }
    thresholds = [value for name in ('minimum', 'baseline', 'peak') for value in numerical[name].values()]
    wearable_openness = {side: float(getattr(measured_verbose, side).openness) for side in _SIDES}
    if not all(math.isfinite(value) for value in thresholds + list(wearable_openness.values())):
        raise ValueError('Prediction diagnostics require finite state and measured openness')

    if bypass:
        stage = 'bypass'
    elif processed[0] <= .5:
        stage = 'absent'
    elif numerical['presence_frames'] <= 20:
        stage = 'warmup'
    else:
        stage = 'expressions'
    branches, mapping_branches = {}, {}
    for eye, side in enumerate(_SIDES):
        mapping = None
        if stage == 'absent':
            branch = 'absence_reset_open' if numerical['absence_frames'] > 5 else 'absence_closed'
        elif stage != 'expressions':
            branch = stage
        else:
            current = raw[1 + eye]
            baseline, minimum = numerical['baseline'][side], numerical['minimum'][side]
            if current > baseline:
                mapping = 'saturated_open'
                mapped = 1.
            elif current > minimum:
                mapping = 'proportional'
                mapped = _float32(_float32(current - minimum) / _float32(baseline - minimum))
            else:
                mapping = 'minimum_clamp'
                mapped = 0.
            branch = mapping
            # RVA13030 can raise a proportional eye to one using the other
            # eye's wide result. No other ready-frame path raises it to one.
            if mapped != 1. and processed[2 + eye] == 1.:
                branch = 'wide_coupling_open'
            # The source tests the retained counter without testing validity
            # again. A counter earned while valid can persist during gaze loss.
            if numerical['closed_valid_origin_frames'][side] > 10:
                branch = 'low_openness_guard'
        branches[side] = branch
        mapping_branches[side] = mapping

    return {
        'schema': 'sranipal-linux-eye-prediction-v1',
        'frame_sequence': int(result.frame_sequence),
        'timestamp_ms': int(result.timestamp_ms),
        'bypass': bypass,
        'raw': raw,
        'processed': processed[:10],
        'validity': {side: int(getattr(measured_verbose, side).validity) for side in _SIDES},
        'origin_valid': {'left': result.left_origin_valid, 'right': result.right_origin_valid},
        'wearable_openness': wearable_openness,
        'state': numerical,
        'stage': stage,
        'mapping_branches': mapping_branches,
        'branches': branches,
    }


class EyePredictionDiagnostics:
    """Count prediction stages and raw ranges while retaining only the last row."""
    def __init__(self):
        self.frames = 0
        self.raw_frames = 0
        self._stage_counts = {}
        self._branch_counts = {side: {} for side in _SIDES}
        self._raw_ranges = [None] * 5
        self._last_frame = None

    def observe(self, result, measured_verbose, memory, *, bypass=False):
        row = prediction_diagnostic_row(result, measured_verbose, memory, bypass=bypass)
        self.frames += 1
        stage = row['stage']
        self._stage_counts[stage] = self._stage_counts.get(stage, 0) + 1
        for side, branch in row['branches'].items():
            counts = self._branch_counts[side]
            counts[branch] = counts.get(branch, 0) + 1
        if row['raw']:
            self.raw_frames += 1
            for index, value in enumerate(row['raw']):
                previous = self._raw_ranges[index]
                self._raw_ranges[index] = [min(previous[0], value), max(previous[1], value)] if previous else [value, value]
        self._last_frame = deepcopy(row)
        return row

    def report(self):
        """Return an owned JSON-safe snapshot with size independent of frame count."""
        return deepcopy({
            'frames': self.frames,
            'raw_frames': self.raw_frames,
            'stage_counts': self._stage_counts,
            'branch_counts': self._branch_counts,
            'raw_ranges': self._raw_ranges,
            'last_frame': self._last_frame,
        })
