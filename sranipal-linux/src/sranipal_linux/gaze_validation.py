"""Measure published SDK gaze against headset-relative VR fixation targets."""
import argparse
from contextlib import ExitStack
import hashlib
from pathlib import Path
import json
import math
import statistics
import sys
import time

from .calibration_backend import default_openvr_library, presentation_backend
from .calibration_targets import UNITY_TO_OPENVR_AXES, WINDOWS_FIVE_TARGETS, WINDOWS_FOCUS_DIAMETER
from .dashboard_gaze import DASHBOARD_RAY_MODEL, SDK_ORIGIN_FROM_OPENVR, SDK_DIRECTION_FROM_OPENVR, dashboard_local_ray
from .pupil_validation import PupilObservation
from .fixation_sdk import bounded_sdk_reader, sdk_reader
from .openvr_calibration_presenter import OpenVRCalibrationPresenter


def transform(point, rows):
    return tuple(sum(a*b for a, b in zip(row[:3], point)) + row[3] for row in rows)


def rigid_coordinate_map(rows):
    return (len(rows) == 3 and all(len(row) == 4 for row in rows)
            and all(type(x) in (float,int) and math.isfinite(x) for row in rows for x in row)
            and all(abs(sum(a*b for a,b in zip(row[:3],other[:3])) - int(i == j)) <= 1e-5
                    for i,row in enumerate(rows) for j,other in enumerate(rows)))


def _gaze_rays(eye, target_m, *, dashboard=False):
    if eye.validity & 3 != 3:
        return None
    if dashboard:
        ray = dashboard_local_ray(eye)
        if ray is None:
            return None
        origin, actual = ray
    else:
        o, d = eye.origin_mm, eye.direction
        origin, actual = (o.x/1000, o.y/1000, o.z/1000), (d.x, d.y, d.z)
    expected = tuple(t - o for t,o in zip(target_m,origin))
    expected_length = math.hypot(*expected)
    actual_length = math.hypot(*actual)
    if not expected_length or not math.isfinite(expected_length) or not actual_length or not math.isfinite(actual_length):
        return None
    expected = tuple(v / expected_length for v in expected)
    actual = tuple(v / actual_length for v in actual)
    return actual, expected


def _angular_separation(actual, expected):
    cross = tuple(actual[(i+1)%3]*expected[(i+2)%3] - actual[(i+2)%3]*expected[(i+1)%3]
                  for i in range(3))
    return math.degrees(math.atan2(math.hypot(*cross), sum(a*b for a,b in zip(actual, expected))))


def angular_error(eye, target_m):
    rays = _gaze_rays(eye, target_m)
    return _angular_separation(*rays) if rays is not None else None


def _openvr_angles(ray, sdk_from_openvr):
    # Invert the orthonormal linear part for a direction. Translation applies
    # to points only and has already been included in the target position.
    x, y, z = ray if sdk_from_openvr is None else (
        sum(ray[i] * sdk_from_openvr[i][j] for i in range(3)) for j in range(3))
    horizontal = math.hypot(x, z)
    yaw = math.degrees(math.atan2(x, -z)) if horizontal > 1e-12 else None
    return yaw, math.degrees(math.atan2(y, horizontal))


def _signed_difference(measured, expected):
    return (measured - expected + 180) % 360 - 180


def _circular_median(values):
    if not values:
        return None
    radians = [math.radians(v) for v in values]
    x = math.fsum(map(math.cos, radians))
    y = math.fsum(map(math.sin, radians))
    if math.hypot(x, y) <= 1e-12 * len(values):
        return None
    center = math.degrees(math.atan2(y, x))
    offset = statistics.median(_signed_difference(v, center) for v in values)
    return _signed_difference(center + offset, 0)


class FixationAngles:
    """Matched gaze and target angles in the headset coordinate frame."""
    def __init__(self):
        self.horizontal = []
        self.vertical = []

    def observe(self, actual, expected):
        if actual[0] is not None and expected[0] is not None:
            self.horizontal.append((actual[0], expected[0]))
        self.vertical.append((actual[1], expected[1]))

    def report(self):
        yaw, target_yaw = zip(*self.horizontal) if self.horizontal else ((), ())
        pitch, target_pitch = zip(*self.vertical) if self.vertical else ((), ())
        return {
            'median_horizontal_error_deg': _circular_median([_signed_difference(a, e) for a, e in self.horizontal]),
            'median_vertical_error_deg': statistics.median(a - e for a, e in self.vertical) if pitch else None,
            'median_angles_deg': {
                'gaze_yaw': _circular_median(yaw), 'target_yaw': _circular_median(target_yaw),
                'gaze_pitch': statistics.median(pitch) if pitch else None,
                'target_pitch': statistics.median(target_pitch) if pitch else None,
            },
        }


def _excursion(first, second, side, axis):
    a = first.get('eyes', {}).get(side, {}).get('median_angles_deg', {})
    b = second.get('eyes', {}).get(side, {}).get('median_angles_deg', {})
    result = {}
    for kind in ('target', 'gaze'):
        key = f'{kind}_{axis}'
        start, end = a.get(key), b.get(key)
        angle = None
        if start is not None and end is not None:
            if any(type(v) not in (int, float) or not math.isfinite(v) for v in (start, end)):
                raise ValueError('Expected finite fixation angles')
            angle = _signed_difference(end, start) if axis == 'yaw' else end - start
        result[f'{kind}_excursion_deg'] = angle
    expected, observed = result['target_excursion_deg'], result['gaze_excursion_deg']
    result['gain'] = observed / expected if observed is not None and expected else None
    return result


def fixation_excursions(targets):
    """Measure left-to-right and bottom-to-top movements between the four corner targets."""
    if len(targets) != len(WINDOWS_FIVE_TARGETS):
        return None
    for row, point in zip(targets, WINDOWS_FIVE_TARGETS):
        if math.dist(row['openvr_target_m'], transform(point, UNITY_TO_OPENVR_AXES)) > 1e-6:
            return None
    pairs = []
    for start, end, axis in ((3, 1, 'yaw'), (2, 4, 'yaw'), (2, 3, 'pitch'), (4, 1, 'pitch')):
        eyes = {side: _excursion(targets[start], targets[end], side, axis)
                for side in ('left', 'right', 'combined')}
        pairs.append({'from_target': start + 1, 'to_target': end + 1, 'axis': axis, 'eyes': eyes})
    return pairs


class GazeContinuity:
    """Track observed usable-to-unusable transitions within a fixation."""
    def __init__(self):
        self.acquired = False
        self.loss_start = None
        self.losses = 0
        self.recovery_ms = []

    def observe(self, usable, stamp_ns):
        if usable:
            if self.loss_start is not None:
                self.recovery_ms.append((stamp_ns - self.loss_start) / 1e6)
                self.loss_start = None
            self.acquired = True
        elif self.acquired and self.loss_start is None:
            self.loss_start = stamp_ns
            self.losses += 1

    def report(self):
        return {'loss_events': self.losses, 'reacquisitions': len(self.recovery_ms),
                'longest_observed_recovery_ms': max(self.recovery_ms, default=None),
                'loss_pending_at_last_sample': self.loss_start is not None}


def measure(target_m, duration, read, *, sdk_from_openvr=None, dashboard=False, discard_first=False,
            seen_sdk_frames=None, clock=time.monotonic_ns, sleep=time.sleep):
    if dashboard and sdk_from_openvr is not None:
        raise ValueError('Select a single fixation ray model')
    if discard_first and seen_sdk_frames is None:
        seen_sdk_frames = set()
    start = clock()
    deadline = start + int(duration * 1e9)
    last = None
    samples = 0
    previous_stamp = start
    max_gap_ns = 0
    binocular_samples = 0
    previous_sequence = None
    previous_directions = {}
    missing_episodes = 0
    missing_polls = 0
    previous_poll_missing = False
    sides = ('left', 'right', 'combined')
    pupils = {side: PupilObservation() for side in ('left', 'right')}
    errors = {side: [] for side in sides}
    continuity = {side: GazeContinuity() for side in sides}
    angular_steps = {side: [] for side in sides}
    angles = {side: FixationAngles() for side in sides}
    while clock() < deadline:
        frame = read()
        if frame is None:
            # The public getter returned DATA_NOT_FOUND during this target.
            # Its first subsequent unseen record is a recovery, not a baseline.
            discard_first = False
            missing_polls += 1
            if not previous_poll_missing:
                missing_episodes += 1
            # Even consecutive SDK sequence numbers can span a period during
            # which the getter returned DATA_NOT_FOUND. Motion across that gap
            # is not a continuous pair for fixation precision.
            previous_sequence = None
            previous_directions.clear()
        previous_poll_missing = frame is None
        if frame and start <= frame.published_monotonic_ns < deadline and frame.identity != last:
            last = frame.identity
            if seen_sdk_frames is not None:
                # Poll return times change even for records cached under a prior target.
                known = last in seen_sdk_frames
                seen_sdk_frames.add(last)
                if known or discard_first:
                    discard_first = False
                    sleep(.002)
                    continue
            samples += 1
            stamp = frame.published_monotonic_ns
            max_gap_ns = max(max_gap_ns, stamp - previous_stamp)
            previous_stamp = stamp
            data = frame.data.verbose
            sequence = frame.data.frame_sequence
            consecutive = previous_sequence is not None and ((sequence - previous_sequence) & 0xffffffff) == 1
            directions = {}
            for side, eye in (('left', data.left), ('right', data.right), ('combined', data.combined.eye)):
                if side in pupils:
                    pupils[side].observe(eye)
                rays = _gaze_rays(eye, target_m, dashboard=dashboard)
                continuity[side].observe(rays is not None, frame.published_monotonic_ns)
                if rays is None:
                    continue
                directions[side] = rays[0]
                if consecutive and side in previous_directions:
                    angular_steps[side].append(_angular_separation(previous_directions[side], rays[0]))
                errors[side].append(_angular_separation(*rays))
                if dashboard or sdk_from_openvr is not None:
                    actual, expected = (_openvr_angles(ray, sdk_from_openvr) for ray in rays)
                    angles[side].observe(actual, expected)
            previous_sequence, previous_directions = sequence, directions
            if 'left' in directions and 'right' in directions:
                binocular_samples += 1
        sleep(.002)
    return {'distinct_publications': samples, 'binocular_samples': binocular_samples,
            'no_frame_episodes': missing_episodes, 'no_frame_polls': missing_polls,
            'pupils_by_eye': {side: item.report() for side, item in pupils.items()},
            'max_interval_without_observation_ms': max(max_gap_ns, deadline - previous_stamp) / 1e6,
            'eyes': {
        side: {'usable_samples': len(values), 'tracking_continuity': continuity[side].report(),
               'consecutive_ray_pairs': len(angular_steps[side]),
               'rms_sample_to_sample_deg': (math.sqrt(statistics.mean(step*step for step in angular_steps[side]))
                                          if angular_steps[side] else None),
               **angles[side].report(),
               'mean_error_deg': statistics.mean(values) if values else None,
               'median_error_deg': statistics.median(values) if values else None,
               'max_error_deg': max(values, default=None)}
        for side, values in errors.items()}}


def fixation_presenter(library, *, backend='openvr', helper=None):
    if backend == 'openxr':
        from .openxr_calibration_presenter import OpenXRCalibrationPresenter
        return OpenXRCalibrationPresenter(coordinate_map=UNITY_TO_OPENVR_AXES,
            width_meters=WINDOWS_FOCUS_DIAMETER, frame='headset', command=[str(helper)] if helper else None)
    if backend != 'openvr':
        raise ValueError('Select the openvr or openxr presentation backend')
    return OpenVRCalibrationPresenter(library, coordinate_map=UNITY_TO_OPENVR_AXES,
                                      width_meters=WINDOWS_FOCUS_DIAMETER, frame='headset')


def measure_fixations(presenter, read, *, seconds, settle_seconds=None, sdk_from_openvr=None, sdk_poll=False,
                      report=None):
    dashboard = sdk_from_openvr is None
    rows = SDK_ORIGIN_FROM_OPENVR if dashboard else sdk_from_openvr
    confirm_visible = getattr(presenter, 'confirm_visible_target', None)
    if report is None:
        report = {}
    report.update(sdk_from_openvr=rows, ray_model=DASHBOARD_RAY_MODEL if dashboard else 'single-rigid-map',
                  sdk_direction_from_openvr=SDK_DIRECTION_FROM_OPENVR if dashboard else [row[:3] for row in rows],
                  seconds_per_target=seconds, settle_seconds=settle_seconds,
                  sample_time_source='SDK poll return' if sdk_poll else 'Linux frame publication', targets=[])
    seen_sdk_frames = set() if sdk_poll else None
    for index, point in enumerate(WINDOWS_FIVE_TARGETS):
        presenter.present(point, index, len(WINDOWS_FIVE_TARGETS))
        prompt = 'Press Enter when steady.' if settle_seconds is None else 'Keep looking at the dot until it moves.'
        print(f'Fixate target {index+1}/{len(WINDOWS_FIVE_TARGETS)}. {prompt}', file=sys.stderr, flush=True)
        if settle_seconds is None:
            input()
        else:
            presenter.wait(settle_seconds)
        if confirm_visible is not None:
            confirm_visible()
        position = transform(point, UNITY_TO_OPENVR_AXES)
        target = transform(position, rows)
        result = measure(position if dashboard else target, seconds, read,
                         sdk_from_openvr=sdk_from_openvr, dashboard=dashboard, discard_first=sdk_poll,
                         seen_sdk_frames=seen_sdk_frames)
        if confirm_visible is not None:
            confirm_visible()
        report['targets'].append(dict(openvr_target_m=position, sdk_target_m=target, **result))
    presenter.clear()
    report['target_excursions'] = fixation_excursions(report['targets'])
    return report


def report_result(report):
    print(json.dumps(report, indent=2, allow_nan=False))
    if report.get('trial_complete') is False or len(report['targets']) != len(WINDOWS_FIVE_TARGETS):
        return 1
    return 0 if all(t['binocular_samples'] for t in report['targets']) else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=('auto', 'openvr', 'openxr'),
                        help='Use native OpenXR on an active Monado runtime, or OpenVR on SteamVR')
    parser.add_argument('--openxr-helper', type=Path, help='Path to the native OpenXR overlay helper')
    parser.add_argument('--library', help='OpenVR shared library')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--sdk-library', help='Read the public Eye v2 SDK directly, for a reference run')
    parser.add_argument('--sdk-call-timeout', type=float, metavar='SECONDS',
                        help='Maximum wait for each native SDK call, including startup and release (default 10 seconds)')
    source.add_argument('--directory', help='Directory containing the live eye.frame')
    parser.add_argument('--sdk-from-openvr', type=float, nargs=12, metavar='M',
                        help='Use one custom 3x4 rigid coordinate map for both origin and direction instead of the Windows dashboard ray')
    parser.add_argument('--seconds', type=float, default=1., help='Observation time per fixation')
    parser.add_argument('--settle-seconds', type=float, help='Wait this long at each target before sampling. The default waits for Enter.')
    args = parser.parse_args(argv)
    try:
        args.backend = presentation_backend(args.backend, library=args.library, helper=args.openxr_helper)
    except ValueError as error:
        parser.error(str(error))
    if args.library is None and args.backend == 'openvr':
        args.library = default_openvr_library()
    if args.openxr_helper is not None and args.backend != 'openxr':
        parser.error('--openxr-helper requires --backend openxr')
    if args.sdk_call_timeout is not None and (not args.sdk_library or not math.isfinite(args.sdk_call_timeout)
                                               or args.sdk_call_timeout <= 0):
        parser.error('--sdk-call-timeout requires --sdk-library and a positive finite timeout')
    if not math.isfinite(args.seconds) or not 0 < args.seconds <= 60:
        parser.error('Choose a finite observation interval above zero and at most 60 seconds')
    if args.settle_seconds is not None and not (0 <= args.settle_seconds <= 60):
        parser.error('Choose a finite settling interval between zero and 60 seconds')
    rows = None if args.sdk_from_openvr is None else [args.sdk_from_openvr[i:i+4] for i in (0,4,8)]
    if rows is not None and not rigid_coordinate_map(rows):
        parser.error('The map requires finite translation and orthonormal axes')
    report = {'presentation_backend': args.backend, 'targets': []}
    try:
        with ExitStack() as stack:
            if args.sdk_library:
                sdk_path = Path(args.sdk_library).resolve(strict=True)
                with sdk_path.open('rb') as sdk_file:
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: sdk_file.read(1024 * 1024), b''):
                        digest.update(chunk)
                report['sdk_library_sha256'] = digest.hexdigest()
                read = stack.enter_context(bounded_sdk_reader(sdk_path, timeout=args.sdk_call_timeout or 10.))
            else:
                from .live_readout import read_live_frame
                def read():
                    return read_live_frame('eye', directory=args.directory)
            presentation = fixation_presenter(args.library, backend=args.backend, helper=args.openxr_helper)
            presenter = stack.enter_context(presentation)
            measure_fixations(presenter, read, seconds=args.seconds, settle_seconds=args.settle_seconds,
                              sdk_from_openvr=rows, sdk_poll=bool(args.sdk_library), report=report)
    except (EOFError, KeyboardInterrupt, AttributeError, RuntimeError, ValueError, OSError) as error:
        reason = str(error) or type(error).__name__
        print(f'Gaze validation interrupted: {reason}', file=sys.stderr)
        report.update(trial_complete=False, error=reason)
        return report_result(report)
    report['trial_complete'] = True
    return report_result(report)


if __name__ == '__main__':
    raise SystemExit(main())
