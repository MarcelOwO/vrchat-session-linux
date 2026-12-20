"""Measure known five-fixation gaze responses through Linux and two Windows Eye v2 SDKs.

With the native SDK and release Rust host built, run in a private loopback namespace:
    PYTHONPATH=src .venv/bin/python tests/verify_windows_fixation_excursions.py SDK_DIR_A SDK_DIR_B

Each directory supplies SRanipal.dll and its transport dependencies. The peer uses
winegcc, wineboot and disposable Wine prefixes. It expects loopback ports 8100/8101.
"""
import argparse
from contextlib import contextmanager, ExitStack
import ctypes as C
import hashlib
import json
import math
import os
from pathlib import Path
import select
import struct
import subprocess
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
from sranipal_linux.dashboard_gaze import DASHBOARD_RAY_MODEL, SDK_DIRECTION_FROM_OPENVR, SDK_ORIGIN_FROM_OPENVR
from sranipal_linux.frames import EyeDataV2, EYE_PREDICTION_END, EYE_VERBOSE_END, publish
from sranipal_linux.gaze_comparison import compare
from sranipal_linux.gaze_validation import fixation_excursions, measure, sdk_reader
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, ask, receive, standalone_host, stop_client
from enrolled_sdk import ENROLLED_CONFIG
from verify_windows_standalone_usb_stereo import PublicSample, build_probe

# Synthetic SDK origins, in mm. Each ray has an independent parallax offset.
ORIGINS = ((-32., -4., 13.), (31., 3., 19.), (1., -2., 15.))
GAINS = {'ideal': (1, 1), 'half': (.5, .5), 'frozen': (0, 0), 'mirrored': (-1, -1),
         'horizontal_mirror': (-1, 1)}
PAIRS = ((4, 2, 'yaw'), (3, 5, 'yaw'), (3, 4, 'pitch'), (5, 2, 'pitch'))
SAMPLES = 3
TARGETS = [(x, y, -z) for x, y, z in WINDOWS_FIVE_TARGETS]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def angles(origin_mm, target):
    x, y, z = (target[0] - origin_mm[0] * .001, target[1] - origin_mm[1] * .001,
               target[2] + origin_mm[2] * .001)
    return math.atan2(x, -z), math.atan2(y, math.hypot(x, z))


def source(target, gains, sequence):
    data = EyeDataV2(frame_sequence=sequence, timestamp=sequence * 8)
    for eye, origin in zip((data.verbose.left, data.verbose.right, data.verbose.combined.eye), ORIGINS):
        center = angles(origin, TARGETS[0])
        yaw, pitch = (c + gain * (a - c) for c, gain, a in zip(center, gains, angles(origin, target)))
        eye.validity = 3
        eye.origin_mm.x, eye.origin_mm.y, eye.origin_mm.z = origin
        eye.direction.x = -math.sin(yaw) * math.cos(pitch)
        eye.direction.y = math.sin(pitch)
        eye.direction.z = math.cos(yaw) * math.cos(pitch)
    return data


def write_source(directory, data):
    aux = bytes(data.verbose) + bytes(EYE_PREDICTION_END - EYE_VERBOSE_END)
    publish(data, directory, eye_aux=aux)


def gaze_bytes(data):
    raw = bytearray(struct.pack('<ii', data.frame_sequence, data.timestamp))
    for eye in (data.verbose.left, data.verbose.right, data.verbose.combined.eye):
        raw.extend(struct.pack('<Q', eye.validity) + bytes(eye.origin_mm) + bytes(eye.direction))
    return raw


def trial(directory, getter):
    sequence = 0
    reports = {}
    observed = hashlib.sha256()
    for name, gains in GAINS.items():
        rows = []
        for target in TARGETS:
            def read():
                nonlocal sequence
                sequence += 1
                expected = source(target, gains, sequence)
                write_source(directory, expected)
                actual = getter()
                if actual is None or gaze_bytes(actual) != gaze_bytes(expected):
                    got = None if actual is None else actual.frame_sequence
                    raise AssertionError(f'{name} SDK gaze/metadata differs at sequence {sequence}, got {got}')
                observed.update(gaze_bytes(actual))
                return SimpleNamespace(data=actual, identity=(actual.frame_sequence, actual.timestamp),
                                       published_monotonic_ns=tick[0])

            # The getters execute synchronously on individually held records.
            # Supply deterministic observation instants rather than Wine IPC wall time.
            tick = [0]
            def advance(_):
                tick[0] += 1_000_000
            result = measure(target, SAMPLES / 1000, read, dashboard=True, clock=lambda: tick[0], sleep=advance)
            if result['binocular_samples'] != SAMPLES or any(
                    e['usable_samples'] != SAMPLES for e in result['eyes'].values()):
                raise AssertionError(f'Missing valid rays in {name} fixation {target}')
            rows.append(dict(result, openvr_target_m=list(target), sdk_target_m=[target[0], target[1], -target[2]]))
        reports[name] = dict(targets=rows, seconds_per_target=SAMPLES / 1000, settle_seconds=0,
                             sdk_from_openvr=SDK_ORIGIN_FROM_OPENVR, sdk_direction_from_openvr=SDK_DIRECTION_FROM_OPENVR,
                             ray_model=DASHBOARD_RAY_MODEL, sample_time_source='held-frame steps')
    return reports, observed.hexdigest()


@contextmanager
def seeded(directory):
    # The original SDK initializes asynchronously and checks for a fresh camera.
    stop = threading.Event()
    frame = source(TARGETS[0], GAINS['ideal'], 0)
    def refresh():
        while not stop.wait(.05):
            write_source(directory, frame)
    write_source(directory, frame)
    worker = threading.Thread(target=refresh)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


def linux_trial(root, library, host, run_trial=trial):
    frames, consumer = root/'linux-frames', root/'linux-client'
    consumer.mkdir(mode=0o700)
    with ExitStack() as stack:
        _, ports = stack.enter_context(standalone_host(frames, executable=host))
        stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(consumer),
            SRANIPAL_LINUX_MASTER_PORT=str(ports[0]), SRANIPAL_LINUX_HID_NODE='frame',
            SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG)))
        # The client directory is empty. Successful reads must use the loopback host.
        with seeded(frames):
            read = stack.enter_context(sdk_reader(library))
        def getter():
            value = read()
            return value.data if value is not None else None
        return run_trial(frames, getter)


def windows_trial(root, sdk, host, run_trial=trial):
    hashes, env = build_probe(sdk, root)
    for key in ('DISPLAY', 'WAYLAND_DISPLAY'):
        env.pop(key, None)
    frames = root/'frames'
    with ExitStack() as stack:
        stack.callback(subprocess.run, ['wineserver', '-w'], env=env, timeout=15, check=True)
        stack.callback(subprocess.run, ['wineserver', '-k'], env=env, timeout=15, check=False)
        subprocess.run(['wineboot', '-i'], env=env, cwd=root, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90, check=True)
        _, ports = stack.enter_context(standalone_host(frames, executable=host, master_port=8100, alive_port=8101))
        with seeded(frames):
            proc = subprocess.Popen([root/'sr_runtime.exe', *map(str, ports), '--stereo-public'], cwd=root,
                                    env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            stack.callback(stop_client, proc)
            if receive(proc) != 'ready':
                raise RuntimeError('Original SDK context failed')
            proc.stdin.write('initialize\n')
            proc.stdin.flush()
            if not select.select([proc.stdout], [], [], 45)[0] or receive(proc) != [1035, 0, 0]:
                raise RuntimeError('Original SDK Eye v2 initialization failed')
        def getter():
            statuses = ask(proc, 'read')
            if statuses[1] == 13:  # DATA_NOT_FOUND from the public Windows getter
                return None
            if statuses[1]:
                raise RuntimeError(f'Original GetEyeData_v2 returned {statuses[1]}')
            snapshot = (root/'stereo-read.bin').read_bytes()
            if len(snapshot) != C.sizeof(PublicSample):
                raise ValueError('Truncated public SDK snapshot')
            return PublicSample.from_buffer_copy(snapshot).v2
        reports, digest = run_trial(frames, getter)
        if ask(proc, 'release') != [1035, 0, 0] or proc.wait(timeout=8):
            raise RuntimeError('Original SDK release failed')
    return reports, digest, hashes


def verify_gains(reports):
    max_error = 0.
    ranges = {}
    for name, report in reports.items():
        excursions = fixation_excursions(report['targets'])
        if [(e['from_target'], e['to_target'], e['axis']) for e in excursions] != list(PAIRS):
            raise AssertionError('Incorrect corner pair or axis')
        measured = {'yaw': [], 'pitch': []}
        for (start, end, axis), row in zip(PAIRS, excursions):
            component = int(axis == 'pitch')
            gain = GAINS[name][component]
            for side, origin in zip(('left', 'right', 'combined'), ORIGINS):
                sample = row['eyes'][side]
                span = math.degrees(angles(origin, TARGETS[end-1])[component] - angles(origin, TARGETS[start-1])[component])
                if abs(sample['target_excursion_deg'] - span) > 2e-6 or abs(sample['gaze_excursion_deg'] - gain * span) > 2e-6:
                    raise AssertionError(f'{name} {axis} {side} excursion differs from injected angles')
                max_error = max(max_error, abs(sample['gain'] - gain))
                measured[axis].append(sample['gain'])
        ranges[name] = {axis: [min(values), max(values)] for axis, values in measured.items()}
    if max_error > 2e-7:
        raise AssertionError(f'Injected gain differs by {max_error}')
    return max_error, ranges


def compare_gains(previous, current):
    max_delta = 0.
    for name, report in current.items():
        for reference_name in ('ideal', name):
            compared = compare(previous[reference_name], report)
            for pair in compared['target_excursions']:
                index = int(pair['axis'] == 'pitch')
                for metrics in pair['eyes'].values():
                    delta = metrics['gain']['candidate_minus_reference']
                    wanted = GAINS[name][index] - GAINS[reference_name][index]
                    if abs(delta - wanted) > 4e-7:
                        raise AssertionError(f'Wrong reported gain delta for {reference_name} vs {name}')
                    if reference_name == name:
                        for metric in metrics.values():
                            max_delta = max(max_delta, abs(metric['candidate_minus_reference']))
    if max_delta != 0:
        raise AssertionError(f'Windows and Linux excursions differ by {max_delta}')
    return max_delta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('windows_sdks', nargs=2, type=Path, help='Directories containing the two original SRanipal.dll versions')
    parser.add_argument('--linux-sdk', default=SDK, type=Path)
    parser.add_argument('--host', default=DEFAULT_HOST, type=Path)
    args = parser.parse_args()
    hosts = []
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        host = args.host.resolve()
        linux, digest = linux_trial(root, args.linux_sdk.resolve(), host)
        error, ranges = verify_gains(linux)
        errors = [error]
        for index, sdk in enumerate(args.windows_sdks):
            build = root/str(index)
            build.mkdir()
            windows, sdk_digest, hashes = windows_trial(build, sdk.resolve(), host)
            error, windows_ranges = verify_gains(windows)
            errors.append(error)
            if windows_ranges != ranges:
                raise AssertionError('Measured gain ranges differ between SDKs')
            if digest != sdk_digest:
                raise AssertionError('Public getter ray digests differ')
            hosts.append(dict(sdk_sha256=hashes['SRanipal'], transport_sha256=hashes['ViveSR_Client'],
                              max_matching_excursion_delta=compare_gains(windows, linux)))
    if len({h['sdk_sha256'] for h in hosts}) != 2:
        raise ValueError('Two distinct original SDKs are required')
    print(json.dumps(dict(scope='Synthetic held-frame GetEyeData_v2, independent per-eye origins, original five targets. '
                                'Scripted observation clock. No headset, physical accuracy or timing measurement.',
                          linux_sdk_sha256=sha(args.linux_sdk), loopback_host_sha256=sha(host), windows_sdks=hosts,
                          getter_ray_sha256_all_clients=digest, sdk_reads_per_client=len(GAINS)*len(TARGETS)*SAMPLES,
                          sdk_origins_mm=ORIGINS, imposed_yaw_pitch_gains=GAINS, verified_corner_pairs=PAIRS,
                          observed_gain_ranges_all_clients=ranges,
                          largest_absolute_gain_error=max(errors), gains_per_client=len(GAINS)*len(PAIRS)*3), indent=2))


if __name__ == '__main__':
    main()
