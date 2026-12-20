"""Headset and IPD fitting stages from the Windows five-point presenter."""
from ctypes import c_float
import math

from .live_readout import read_live_frame


def _f(value):
    return c_float(value).value


# Key times, values and unweighted tangents of the scene's handleCurve.
IPD_HANDLE_CURVE = ((-.29999998211860657, -.9999914169311523, 5.25476598739624),
                    (0., 0., 1.7073090076446533),
                    (.29999998211860657, 1., 5.170683860778809))
# The height marker starts at local Y=25. A measurement places it at 80*y - 16.
INITIAL_HEIGHT_POSITION = (25. + 16.) / 80.


def _handle_displacement(error):
    """Evaluate the clamped Unity Hermite curve in normalized dial travel."""
    a, b = IPD_HANDLE_CURVE[:2] if error < 0 else IPD_HANDLE_CURVE[1:]
    span = b[0] - a[0]
    t = max(0., min(1., (error-a[0])/span))
    u = 1-t
    return u*u*((1+2*t)*a[1] + t*span*a[2]) + t*t*((3-2*t)*b[1] - u*span*b[2])


def fit_sample(stage, eyes, ipd_meters=None):
    """Return the fitting cue and marker position from one legacy VerboseData sample."""
    if stage not in ('height', 'ipd'):
        raise ValueError('Unknown headset fitting stage')
    mask = 16 if stage == 'height' else 1
    if eyes is None or not (eyes.left.validity & eyes.right.validity & mask):
        return 'no-data', None
    left, right = eyes.left.pupil_position, eyes.right.pupil_position
    if stage == 'height':
        height = _f(_f(left.y + right.y) / 2)
        if _f(.35) < height < _f(.65):
            return 'aligned', height
        if height < _f(.35):
            return 'up', height
        if height > _f(.65):
            return 'down', height
        # At either exact boundary the source resets the good timer without
        # entering a directional branch.
        return 'boundary', height
    # The IPD coroutine checks origin validity, then reads pupil X.
    ipd_mm = _f(ipd_meters * 1000)
    ratio = _f(_f(1 - left.x) + right.x)
    estimated_mm = _f(ipd_mm + _f(_f(ratio - 1) * 30))
    if estimated_mm < 62 or estimated_mm > 69:
        limit = 62 if estimated_mm < 62 else 69
        ratio = _f(1 + _f(_f(limit - ipd_mm) / 30))
    error = _f(ratio - 1)
    cue = 'aligned' if abs(error) < _f(.06) else ('clockwise' if ratio > 1 else 'counterclockwise')
    return cue, _handle_displacement(error)


class FitStage:
    def __init__(self, stage):
        self.stage = stage
        self.times = {}
        self.cue = stage
        self.progress = 0.
        self.position = INITIAL_HEIGHT_POSITION if stage == 'height' else 0.
        self.height_arrow = None

    @property
    def marker(self):
        # Both IPD handles start hidden; the white height marker starts visible.
        return None if self.cue == 'ipd' else (self.stage, self.position)

    def update(self, direction, dt, position=None):
        """Advance one display tick. Missing data leaves the other timers intact."""
        elapsed = self.times
        if position is not None:
            if self.stage == 'ipd':
                self.position += (position - self.position) * min(1., dt*10)
            else:
                self.position = position
        if direction == 'no-data':
            elapsed[direction] = _f(elapsed.get(direction, 0.) + dt)
            if elapsed[direction] > _f(.4):
                self.cue = direction
                self.progress = 0.
            return self.cue, self.progress, False
        elapsed['no-data'] = 0.
        if direction == 'aligned':
            for other in ('up', 'down'):
                elapsed[other] = 0.
            elapsed[direction] = _f(elapsed.get(direction, 0.) + dt)
            good = elapsed[direction]
            if good > _f(.4):
                self.cue = 'aligned'
                self.height_arrow = None
            self.progress = max(0., min(1., (good - _f(.4)) / _f(2.6)))
            return self.cue, self.progress, good > 3.
        elapsed['aligned'] = 0.
        self.progress = 0.
        if direction in ('up', 'down'):
            elapsed['down' if direction == 'up' else 'up'] = 0.
            elapsed[direction] = _f(elapsed.get(direction, 0.) + dt)
            if elapsed[direction] > _f(.4):
                self.cue = direction
                self.height_arrow = direction
        elif self.stage == 'ipd':
            # The IPD knob direction appears immediately on an out-of-range sample.
            self.cue = direction
        return self.cue, 0., False


class FittingCancelled(RuntimeError):
    pass


def guide_fit(presenter, directory, *, timeout=None):
    """Use fresh published eye frames; finish before reserving a calibration handle."""
    deadline = presenter.clock() + timeout if timeout is not None else math.inf
    dashboard_was_open = presenter.dashboard_visible()

    def check_session():
        nonlocal dashboard_was_open
        visible = presenter.dashboard_visible()
        if visible and not dashboard_was_open:
            raise FittingCancelled('Calibration cancelled from the SteamVR dashboard')
        dashboard_was_open = visible
        now = presenter.clock()
        if now >= deadline:
            raise TimeoutError('Headset fitting timed out before calibration started')
        return now

    def hold(seconds):
        until = presenter.clock() + seconds
        while (remaining := until - check_session()) > 0:
            presenter.sleep(min(.05, remaining))

    try:
        for stage in ('height', 'ipd'):
            state = FitStage(stage)
            previous = check_session()
            presenter.show_fit_cue(stage, 0., marker=state.marker)
            while True:
                now = check_session()
                frame = read_live_frame('eye-v1', directory=directory)
                eyes = frame.data.verbose if frame is not None else None
                ipd = presenter.read_ipd().selected_meters() if stage == 'ipd' else None
                direction, position = fit_sample(stage, eyes, ipd)
                dt = _f(now - previous)
                cue, progress, complete = state.update(direction, dt, position)
                previous = now
                if complete:
                    break
                presenter.show_fit_cue(cue, progress, marker=state.marker, height_arrow=state.height_arrow)
                presenter.sleep(1 / 60)
            presenter.show_fit_cue(stage + '-ok', 0., marker=state.marker)
            hold(1.5)
    finally:
        presenter.end_fit()
    # State_Ready hides the fitting canvas before its one-second transition.
    hold(1.)
