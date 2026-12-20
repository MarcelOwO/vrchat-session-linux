"""Compare pupil fields, partial gaze loss and public DATA_NOT_FOUND on three Eye v2 SDKs.

Run as tests/verify_windows_fixation_excursions.py, with the same two SDK directories.
"""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace

from sranipal_linux.dashboard_gaze import DASHBOARD_RAY_MODEL, SDK_DIRECTION_FROM_OPENVR, SDK_ORIGIN_FROM_OPENVR
from sranipal_linux.gaze_comparison import compare
from sranipal_linux.gaze_validation import measure
from verify_windows_fixation_excursions import (
    DEFAULT_HOST, SDK, TARGETS, linux_trial, sha, source, windows_trial, write_source,
)

# (left, right, combined) validity masks. Gaze needs bits 0 and 1 together.
# Diameter and position are independent bits 2 and 4, including during gaze loss.
MASKS = ((23, 23, 3), (6, 19, 3), (16, 4, 0), (19, 6, 3), (7, 19, 3),
         (23, 23, 3), (23, 23, 3), (7, 16, 0))
POLLS = (1, 2, 3, 4, 5, None, None, 6, 7, 8)
RECOVERY_WINDOWS = ((1, 2, 2), (None, None, 2, 3, None, 3, 4),
                    (None, 1, 2, 3, 4), (None, None, 5, 5))
STEP_NS = 1_000_000


def recovery_at_fixation_start(directory, getter):
    seen = set()
    rows = []
    for polls in RECOVERY_WINDOWS:
        tick = [0]
        def advance(_):
            tick[0] += 1
        def read():
            identity = polls[tick[0]]
            if identity is None:
                (directory / 'eye.frame').unlink(missing_ok=True)
                if getter() is not None:
                    raise AssertionError('Expected DATA_NOT_FOUND during the recovery trial')
                return None
            expected = source(TARGETS[0], (1, 1), 1)
            expected.timestamp = identity * 8
            write_source(directory, expected)
            actual = getter()
            if actual is None or bytes(actual) != bytes(expected):
                raise AssertionError(f'Unexpected SDK record for timestamp {expected.timestamp}')
            return SimpleNamespace(data=actual, identity=(actual.frame_sequence, actual.timestamp),
                                   published_monotonic_ns=tick[0] * STEP_NS)
        row = measure(TARGETS[0], len(polls)/1000, read, dashboard=True, discard_first=True,
                      seen_sdk_frames=seen, clock=lambda: tick[0] * STEP_NS, sleep=advance)
        rows.append({key: row[key] for key in ('distinct_publications', 'binocular_samples', 'no_frame_episodes',
                                               'no_frame_polls', 'max_interval_without_observation_ms')})
    for key in ('distinct_publications', 'binocular_samples'):
        if [row[key] for row in rows] != [1, 2, 0, 1]:
            raise AssertionError(f'Incorrect SDK recovery counts for {key}: {rows}')
    return rows


def stimulus(target, target_index, frame):
    data = source(target, (1, 1), 8 * target_index + frame)
    eyes = (data.verbose.left, data.verbose.right, data.verbose.combined.eye)
    for eye, mask in zip(eyes, MASKS[frame - 1]):
        eye.validity = mask
        # The largest movement spans consecutive sequence numbers with no frame in between.
        eye.direction.x += .25 if frame >= 6 else 0
    for side, eye in enumerate(eyes[:2]):
        eye.pupil_diameter_mm = 3 + side * 2 + frame / 4
        x = frame / 8 if side == 0 else 1 - frame / 8
        eye.pupil_position.x, eye.pupil_position.y = x, 1 - x
    return data


def trial(directory, getter):
    digest = hashlib.sha256()
    rows = []
    for index, target in enumerate(TARGETS):
        clock_ns = 0

        def advance(_):
            nonlocal clock_ns
            clock_ns += STEP_NS

        def read():
            frame = POLLS[clock_ns // STEP_NS]
            if frame is None:
                (directory / 'eye.frame').unlink(missing_ok=True)
                if getter() is not None:
                    raise AssertionError('Expected DATA_NOT_FOUND while eye.frame was absent')
                digest.update(b'\x0d')
                return None
            expected = stimulus(target, index, frame)
            write_source(directory, expected)
            actual = getter()
            if actual is None or bytes(actual) != bytes(expected):
                raise AssertionError(f'GetEyeData_v2 differed at target {index + 1}, frame {frame}')
            digest.update(b'\0' + bytes(actual))
            return SimpleNamespace(data=actual, identity=(actual.frame_sequence, actual.timestamp),
                                   published_monotonic_ns=clock_ns)

        row = measure(target, len(POLLS) / 1000, read, dashboard=True, clock=lambda: clock_ns, sleep=advance)
        rows.append(dict(row, openvr_target_m=list(target), sdk_target_m=[target[0], target[1], -target[2]]))
    return dict(targets=rows, seconds_per_target=len(POLLS) / 1000, settle_seconds=0,
                sdk_from_openvr=SDK_ORIGIN_FROM_OPENVR, sdk_direction_from_openvr=SDK_DIRECTION_FROM_OPENVR,
                ray_model=DASHBOARD_RAY_MODEL, sample_time_source='scripted 1 ms polls',
                initial_recovery=recovery_at_fixation_start(directory, getter)), digest.hexdigest()


def checked_metrics(group, **expected):
    for name, value in expected.items():
        if group[name] != dict(reference=value, candidate=value, candidate_minus_reference=0):
            raise AssertionError(f'Unexpected {name}: {group[name]}, expected {value} for both SDKs')
    return {name: group[name]['reference'] for name in expected}


def verify(reference, candidate):
    comparison = compare(reference, candidate)
    summaries = []
    for paired, row in zip(comparison['targets'], reference['targets']):
        summary = checked_metrics(paired, no_frame_episodes=1, max_interval_without_observation_ms=3,
                                  binocular_fraction=.5)
        if paired['distinct_publications'] != [8, 8] or row['no_frame_polls'] != 2:
            raise AssertionError('Expected eight fresh frames and two missing polls')
        summary.update(distinct_publications=row['distinct_publications'], no_frame_polls=row['no_frame_polls'], eyes={})
        for side, usable, pairs, losses, returns, recovery, pending in (
                ('left', 6, 3, 1, 1, 2, False),
                ('right', 5, 2, 2, 1, 2, True),
                ('combined', 6, 3, 2, 1, 1, True)):
            eye = paired['eyes'][side]
            output = checked_metrics(eye['tracking_continuity'], loss_events=losses,
                                     reacquisitions=returns, longest_observed_recovery_ms=recovery)
            output.update(checked_metrics(eye, usable_fraction=usable / 8, rms_sample_to_sample_deg=0))
            if (eye['consecutive_ray_pairs'] != [pairs, pairs] or
                    eye['tracking_continuity']['loss_pending_at_last_sample'] != [pending, pending]):
                raise AssertionError(f'Wrong {side} precision links or final loss status')
            output['consecutive_ray_pairs'] = eye['consecutive_ray_pairs'][0]
            output['loss_pending_at_last_sample'] = eye['tracking_continuity']['loss_pending_at_last_sample'][0]
            if side != 'combined':
                # Independent hand-counted medians and flag counts for the eight masks.
                d, x, y, d_count, pos_count = ((4.375, .5, .5, 6, 5) if side == 'left'
                                                else (6, .3125, .6875, 5, 6))
                output['pupil'] = checked_metrics(eye['pupil'], median_diameter_mm=d, median_sensor_x=x,
                                                  median_sensor_y=y, diameter_valid_fraction=d_count / 8,
                                                  position_valid_fraction=pos_count / 8)
            summary['eyes'][side] = output
        summaries.append(summary)
    if any(item != summaries[0] for item in summaries):
        raise AssertionError('Expected identical pupil and loss behavior across all five targets')
    return summaries[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('windows_sdks', nargs=2, type=Path)
    parser.add_argument('--linux-sdk', default=SDK, type=Path)
    parser.add_argument('--host', default=DEFAULT_HOST, type=Path)
    args = parser.parse_args()
    hosts = []
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        host = args.host.resolve()
        linux, digest = linux_trial(root, args.linux_sdk.resolve(), host, trial)
        for index, sdk in enumerate(args.windows_sdks):
            build = root / str(index)
            build.mkdir()
            windows, sdk_digest, hashes = windows_trial(build, sdk.resolve(), host, trial)
            if digest != sdk_digest or windows != linux:
                raise AssertionError('Public getter bytes, statuses or fixation reports differed across SDKs')
            metrics = verify(windows, linux)
            hosts.append(dict(sdk_sha256=hashes['SRanipal'], transport_sha256=hashes['ViveSR_Client']))
    if len({h['sdk_sha256'] for h in hosts}) != 2:
        raise ValueError('Two distinct original SDKs are required')
    print(json.dumps(dict(scope='Five synthetic held fixations in a private loopback host. '
                          'Scripted observation times. These readings do not measure headset performance.',
                          linux_sdk_sha256=sha(args.linux_sdk), loopback_host_sha256=sha(host), windows_sdks=hosts,
                          getter_status_and_frame_sha256_all_clients=digest,
                          pupil_loss_reads_in_digest_per_client=len(POLLS)*len(TARGETS),
                          sdk_reads_per_client=len(POLLS)*len(TARGETS) + sum(map(len, RECOVERY_WINDOWS)),
                          initial_recovery_timestamp_ids_per_window=RECOVERY_WINDOWS,
                          initial_recovery_extra_reads_per_client=sum(map(len, RECOVERY_WINDOWS)),
                          initial_recovery_metrics_all_clients=linux['initial_recovery'],
                          validity_masks_left_right_combined=MASKS, held_frame_numbers_per_target=POLLS,
                          missing_getter_status=13, metrics_each_target_all_clients=metrics), indent=2))


if __name__ == '__main__':
    main()
