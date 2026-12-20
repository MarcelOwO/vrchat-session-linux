"""Compare two fixation reports collected with the same target geometry and duration."""
import argparse
import json
import math
from pathlib import Path
import sys

from .gaze_validation import _signed_difference, fixation_excursions, rigid_coordinate_map
from .dashboard_gaze import DASHBOARD_RAY_MODEL, SDK_DIRECTION_FROM_OPENVR, SDK_ORIGIN_FROM_OPENVR


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('Expected a finite numeric measurement')
    return value


def _coordinates(point):
    if not isinstance(point, list) or len(point) != 3:
        raise ValueError('Expected a 3D target position')
    return tuple(map(_number, point))


def _coverage(count, samples):
    if type(samples) is not int or type(count) is not int or not 0 <= count <= samples:
        raise ValueError('Invalid usable or total sample count')
    return count / samples if samples else None


def _comparison(reference, candidate, *, circular=False):
    for value in (reference, candidate):
        if value is not None:
            _number(value)
    delta = None
    if reference is not None and candidate is not None:
        delta = _signed_difference(candidate, reference) if circular else candidate - reference
    return {'reference': reference, 'candidate': candidate, 'candidate_minus_reference': delta}


def _ray_geometry(report):
    rows = report['sdk_from_openvr']
    if not rigid_coordinate_map(rows):
        raise ValueError('Invalid SDK coordinate transform')
    rows = tuple(map(tuple, rows))
    model = report.get('ray_model', 'single-rigid-map')
    if model == DASHBOARD_RAY_MODEL:
        if rows != SDK_ORIGIN_FROM_OPENVR:
            raise ValueError('Invalid dashboard origin coordinate transform')
        expected_axes = SDK_DIRECTION_FROM_OPENVR
    elif model == 'single-rigid-map':
        expected_axes = tuple(row[:3] for row in rows)
    else:
        raise ValueError('Unknown fixation ray model')
    axes = report.get('sdk_direction_from_openvr', expected_axes if model == 'single-rigid-map' else ())
    if (not isinstance(axes, (list, tuple)) or not all(isinstance(row, (list, tuple)) for row in axes)
            or tuple(tuple(map(_number, row)) for row in axes) != expected_axes):
        raise ValueError('Invalid fixation direction axes')
    return model, rows, expected_axes


def _compare_excursions(reference, candidate):
    first, second = fixation_excursions(reference), fixation_excursions(candidate)
    if first is None or second is None:
        return None
    comparisons = []
    for a, b in zip(first, second):
        eyes = {}
        for side, observed in a['eyes'].items():
            eyes[side] = {key: _comparison(value, b['eyes'][side][key]) for key, value in observed.items()}
        comparisons.append({**a, 'eyes': eyes})
    return comparisons


def _compare_pupils(first, second, side):
    pair = [row.get('pupils_by_eye', {}).get(side, {}) for row in (first, second)]
    result = {'median_diameter_mm': _comparison(*(eye.get('median_diameter_mm') for eye in pair))}
    for field in ('diameter', 'position'):
        counts = [eye.get(f'{field}_validity_samples') for eye in pair]
        result[f'{field}_valid_fraction'] = _comparison(*(
            _coverage(count, row['distinct_publications']) if count is not None else None
            for count, row in zip(counts, (first, second))))
    positions = [eye.get('median_sensor_position_xy') for eye in pair]
    for point in positions:
        if point is not None and (not isinstance(point, (list, tuple)) or len(point) != 2):
            raise ValueError('Expected two pupil sensor coordinates')
    for index, axis in enumerate(('x', 'y')):
        result[f'median_sensor_{axis}'] = _comparison(*(p[index] if p is not None else None for p in positions))
    return result


def compare(reference, candidate):
    if any(report.get('trial_complete') is False for report in (reference, candidate)):
        raise ValueError('Interrupted fixation trials cannot be compared as completed runs')
    geometry = _ray_geometry(reference)
    for report in (reference, candidate):
        if _number(report['seconds_per_target']) <= 0 or len(report['targets']) != 5:
            raise ValueError('Expected five timed fixations')
        settle = report.get('settle_seconds')
        if settle is not None and _number(settle) < 0:
            raise ValueError('Invalid settling interval')
    if geometry != _ray_geometry(candidate) or reference['seconds_per_target'] != candidate['seconds_per_target']:
        raise ValueError('Fixation reports use different coordinate transforms or observation durations')
    targets = []
    for first, second in zip(reference['targets'], candidate['targets']):
        for key in ('openvr_target_m','sdk_target_m'):
            if _coordinates(first[key]) != _coordinates(second[key]):
                raise ValueError('Fixation targets differ in position or order')
        observed = [t['distinct_publications'] for t in (first, second)]
        binocular = [_coverage(t['binocular_samples'], n) for t,n in zip((first,second),observed)]
        eyes = {}
        for side in ('left','right','combined'):
            a, b = first['eyes'][side], second['eyes'][side]
            coverage = [_coverage(e['usable_samples'], n) for e,n in zip((a,b),observed)]
            metrics = {'usable_fraction': _comparison(*coverage)}
            metrics['median_error_deg'] = _comparison(a['median_error_deg'], b['median_error_deg'])
            for key in ('median_horizontal_error_deg','median_vertical_error_deg','rms_sample_to_sample_deg'):
                metrics[key] = _comparison(a.get(key), b.get(key), circular=key=='median_horizontal_error_deg')
            metrics['consecutive_ray_pairs'] = [a.get('consecutive_ray_pairs'), b.get('consecutive_ray_pairs')]
            continuity = [eye.get('tracking_continuity', {}) for eye in (a, b)]
            metrics['tracking_continuity'] = {key: _comparison(*(item.get(key) for item in continuity))
                for key in ('loss_events', 'reacquisitions', 'longest_observed_recovery_ms')}
            metrics['tracking_continuity']['loss_pending_at_last_sample'] = [
                item.get('loss_pending_at_last_sample') for item in continuity]
            if side != 'combined':
                metrics['pupil'] = _compare_pupils(first, second, side)
            eyes[side] = metrics
        targets.append({'openvr_target_m': first['openvr_target_m'], 'sdk_target_m': first['sdk_target_m'],
                        'distinct_publications': observed,'binocular_fraction': _comparison(*binocular), 'eyes': eyes,
                        'no_frame_episodes': _comparison(first.get('no_frame_episodes'), second.get('no_frame_episodes')),
                        'max_interval_without_observation_ms': _comparison(first.get('max_interval_without_observation_ms'),
                                                                          second.get('max_interval_without_observation_ms'))})
    return {'seconds_per_target': reference['seconds_per_target'], 'sdk_from_openvr': reference['sdk_from_openvr'],
            'ray_model': geometry[0], 'sdk_direction_from_openvr': geometry[2],
            'settle_seconds': [r.get('settle_seconds') for r in (reference,candidate)],
            'targets': targets, 'target_excursions': _compare_excursions(reference['targets'], candidate['targets']),
            'sample_time_sources': [r['sample_time_source'] for r in (reference,candidate)],
            'sdk_library_sha256': [r.get('sdk_library_sha256') for r in (reference,candidate)]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reference', type=Path)
    parser.add_argument('candidate', type=Path)
    args = parser.parse_args(argv)
    try:
        # PowerShell may redirect the Windows SDK report as UTF-16 with a BOM.
        report = compare(json.loads(args.reference.read_bytes()), json.loads(args.candidate.read_bytes()))
        print(json.dumps(report,indent=2,allow_nan=False))
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as error:
        print(f'Cannot compare gaze reports: {error}', file=sys.stderr)
        return 1
    return 0 if all(t['binocular_fraction'][key] for t in report['targets'] for key in ('reference','candidate')) else 2


if __name__ == '__main__':
    raise SystemExit(main())
