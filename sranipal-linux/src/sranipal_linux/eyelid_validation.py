"""Measure held bilateral openness and independent winks from Eye v2 output."""
import argparse
import json
import math
from pathlib import Path
import sys
import time

from .live_readout import read_live_frame


class SampleRange:
    def __init__(self):
        self.count = 0
        self.low = self.high = None

    def add(self, values):
        self.count += 1
        self.low = values if self.low is None else list(map(min, self.low, values))
        self.high = values if self.high is None else list(map(max, self.high, values))

    def span(self, *, stop=None):
        low = (self.low or [])[:stop]
        high = (self.high or [])[:stop]
        return max((b-a for a,b in zip(low, high)), default=0.)


OPEN_THRESHOLD = 0.7
CLOSED_THRESHOLD = 0.3


def valid_openness(eye):
    return bool(eye.validity & 8) and 0 <= eye.openness <= 1


class EyeExpressionObservation:
    def __init__(self):
        self.openness = SampleRange()
        self.expression = SampleRange()
        self.cycles = 0
        self.stage = 'await_open'
        self.previous_ns = None
        self.intermediate_samples = 0
        self.intermediate_start_ns = None
        self.longest_intermediate_ns = 0

    def observe(self, eye, expression, stamp_ns):
        values = [expression.wide, expression.squeeze, expression.frown]
        if all(map(math.isfinite, values)):
            self.expression.add(values)
        if (self.previous_ns is not None and
                not 0 < stamp_ns - self.previous_ns <= 500_000_000):
            self.stage = 'await_open'
        # A held partial closure needs closely spaced distinct publications.
        # A stalled frame or an isolated intermediate value is insufficient.
        if (self.previous_ns is not None and
                not 0 < stamp_ns - self.previous_ns <= 100_000_000):
            self.intermediate_start_ns = None
        self.previous_ns = stamp_ns
        if not valid_openness(eye):
            self.stage = 'await_open'
            self.intermediate_start_ns = None
            return
        self.openness.add([eye.openness])
        if CLOSED_THRESHOLD < eye.openness < OPEN_THRESHOLD:
            self.intermediate_samples += 1
            if self.intermediate_start_ns is None:
                self.intermediate_start_ns = stamp_ns
            self.longest_intermediate_ns = max(self.longest_intermediate_ns,
                                               stamp_ns - self.intermediate_start_ns)
        else:
            self.intermediate_start_ns = None
        if eye.openness >= OPEN_THRESHOLD:
            if self.stage == 'closed':
                self.cycles += 1
            self.stage = 'open'
        elif eye.openness <= CLOSED_THRESHOLD and self.stage == 'open':
            self.stage = 'closed'

    def report(self):
        ranges = {}
        for index, name in enumerate(('wide', 'squeeze', 'frown')):
            ranges[name] = (self.expression.high[index] - self.expression.low[index]
                            if self.expression.count else None)
        return {'valid_openness_samples': self.openness.count,
                'openness_span': self.openness.span() if self.openness.count else None,
                'intermediate_openness_samples': self.intermediate_samples,
                'longest_intermediate_openness_ms': self.longest_intermediate_ns / 1e6,
                'open_close_open_cycles': self.cycles, 'expression_spans': ranges}


class EyeWinkObservation:
    """Count open/held-closed/open cycles while the opposite eye stays open."""
    def __init__(self):
        self.cycles = 0
        self.previous_ns = None
        self.longest_closed_ns = 0
        self._reset_candidate()

    def _reset_candidate(self):
        self.stage = 'await_open'
        self.closed_start_ns = None
        self.qualified = False

    def observe(self, eye, other, stamp_ns):
        if (self.previous_ns is not None and
                not 0 < stamp_ns - self.previous_ns <= 100_000_000):
            self._reset_candidate()
        self.previous_ns = stamp_ns
        if not (valid_openness(eye) and valid_openness(other) and other.openness >= OPEN_THRESHOLD):
            self._reset_candidate()
            return
        if eye.openness >= OPEN_THRESHOLD:
            if self.stage == 'closed' and self.qualified:
                self.cycles += 1
            self._reset_candidate()
            self.stage = 'open'
        elif eye.openness <= CLOSED_THRESHOLD:
            if self.stage in ('open', 'closed'):
                self.stage = 'closed'
                if self.closed_start_ns is None:
                    self.closed_start_ns = stamp_ns
                held_ns = stamp_ns - self.closed_start_ns
                self.longest_closed_ns = max(self.longest_closed_ns, held_ns)
                self.qualified |= held_ns >= 500_000_000
        else:
            # Smooth closing/reopening is allowed, but separate short closures
            # cannot add up to a sustained hold.
            self.closed_start_ns = None

    def report(self):
        return {'completed_winks': self.cycles,
                'longest_closed_while_other_open_ms': self.longest_closed_ns / 1e6}


class EyelidTrial:
    """Track eyelids within one continuous sequence of published Eye v2 samples."""
    def __init__(self):
        self.samples_by_source = dict.fromkeys(('camera', 'wearable-only', 'sdk-only', 'public-sdk'), 0)
        self.segments = 0
        self.available = False
        self.source = None
        self.last_key = self.last_stamp = None
        self._reset_gestures()

    def _reset_gestures(self):
        self.expressions = {side: EyeExpressionObservation() for side in ('left', 'right')}
        self.winks = {side: EyeWinkObservation() for side in self.expressions}
        self.binocular_hold_ns = 0

    def observe(self, frame, *, source=None):
        if frame is None:
            self.available = False
            self.last_key = None
            return
        data = frame.data
        key = (data.frame_sequence, data.timestamp)
        if source is None:
            source = ('wearable-only' if frame.wearable_only else
                      'camera' if frame.auxiliary_present else 'sdk-only')
        stamp = frame.published_monotonic_ns
        if self.source == source and key == self.last_key:
            # A public getter may keep returning an old record with a fresh poll time.
            if stamp - self.last_stamp > 500_000_000:
                self.available = False
            return
        # The SDK exposes its wrapping 32-bit sequence as a signed integer.
        advance = (key[0] - self.last_key[0]) & 0xffffffff if self.last_key is not None else 0
        if (not self.available or source != self.source or not 0 < advance < (1 << 31)
                or not 0 < stamp - self.last_stamp <= 500_000_000):
            self._reset_gestures()
            self.segments += 1
        self.available = True
        self.source = source
        self.last_key, self.last_stamp = key, stamp
        self.samples_by_source[source] += 1
        for side, other in (('left', 'right'), ('right', 'left')):
            eye = getattr(data.verbose, side)
            stats = self.expressions[side]
            stats.observe(eye, getattr(data, side + '_expression'), stamp)
            self.winks[side].observe(eye, getattr(data.verbose, other), stamp)
        starts = [item.intermediate_start_ns for item in self.expressions.values()]
        if all(start is not None for start in starts):
            self.binocular_hold_ns = max(self.binocular_hold_ns, stamp - max(starts))

    def half_open_passed(self):
        return self.binocular_hold_ns >= 500_000_000 and all(
            item.cycles > 0 for item in self.expressions.values())

    def wink_passed(self, target):
        return all((item.cycles > 0) == (target in ('both', side))
                   for side, item in self.winks.items())


def observe_running_eyelids(duration, wink_target=None, *, sdk_read=None):
    trial = EyelidTrial()
    print('Hold both eyes half open for one second, then fully close and reopen them.',
          file=sys.stderr, flush=True)
    if wink_target:
        eye = 'each eye in turn' if wink_target == 'both' else f'only your {wink_target} eye'
        print(f'Also wink {eye}, holding it closed for one second while keeping the other open.',
              file=sys.stderr, flush=True)
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        if sdk_read is None:
            trial.observe(read_live_frame('eye'))
        else:
            trial.observe(sdk_read(), source='public-sdk')
        time.sleep(.004)
    half_open = trial.available and trial.source in ('public-sdk', 'camera') and trial.half_open_passed()
    result = dict(mode='observe-eyelids', samples_by_source=trial.samples_by_source,
                  sample_time_source='sdk-poll' if sdk_read is not None else 'host-publication',
                  observed_segments=trial.segments, fresh_at_last_poll=trial.available,
                  last_source=trial.source, longest_binocular_intermediate_ms=trial.binocular_hold_ns / 1e6,
                  expressions_by_eye={side: stats.report() for side, stats in trial.expressions.items()},
                  half_open_check_passed=half_open)
    # The public getter does not identify a predictor or distinguish untouched
    # caller expression fields from six genuine zero weights.
    if trial.source != 'camera':
        for values in result['expressions_by_eye'].values():
            values['expression_spans'] = None
    if wink_target:
        result.update(wink_target=wink_target, winks_by_eye={side: stats.report() for side, stats in trial.winks.items()},
                      wink_check_passed=trial.available and trial.wink_passed(wink_target))
    result['capture_passed'] = half_open and result.get('wink_check_passed', True)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='Measure eyelid gestures through a running Eye v2 SDK')
    parser.add_argument('--sdk-library', type=Path, required=True, help='Linux libSRanipal.so or Windows x64 SRanipal.dll')
    parser.add_argument('--duration', type=int, default=15, metavar='SECONDS')
    parser.add_argument('--check-winks', nargs='?', const='both', choices=('both', 'left', 'right'))
    args = parser.parse_args(argv)
    if args.duration <= 0:
        parser.error('--duration must be positive')
    from .fixation_sdk import bounded_sdk_reader
    try:
        with bounded_sdk_reader(args.sdk_library) as read:
            result = observe_running_eyelids(args.duration, args.check_winks, sdk_read=read)
    except (OSError, RuntimeError, ValueError) as error:
        print(f'Eyelid SDK observation failed: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result['capture_passed'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
