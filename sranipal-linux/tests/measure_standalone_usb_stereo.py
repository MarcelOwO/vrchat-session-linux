"""A release-only synthetic 12-second USB cadence measurement. Run explicitly with --report."""
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import statistics
import struct
import subprocess
import sys
import tempfile
import time

from sranipal_linux.live_readout import read_live_frame
from test_eye_service_integration import desc, uint
from test_rust_eye_acquisition import fixture_binary
from test_rust_eye_acquisition_vrcft import ModuleTrial
from test_rust_eye_replay import ASSETS, image
from test_rust_eye_vrcft import APPLICATION, MODULE
from test_rust_hosted_eye_prediction import STEREO_LEVELS
from test_standalone_host_vrcft import connected_to_host
from test_standalone_sdk_clients import DEFAULT_HOST, standalone_host
from test_standalone_predictor_recovery import current_predictions, start_predictors
from test_runtime_global_modules import WireClient
from test_standalone_usb_stereo import tracker_gaze

FIXTURE = 'eye_stream::driver::tests::usb::acquisition::cadence::cadence_for_external_reader'
FRAMES = 1440
FPS = 120


def make_input(directory):
    stamp_field = desc(0x20bb9) + uint(1) + b'\x06\x00\x00\x00\x08'
    with (directory / 'input').open('wb') as capture:
        for tick in range(FRAMES):
            seq = 2 + tick
            messages = []
            if tick % 2 == 0:
                levels = STEREO_LEVELS[(tick // 2) % len(STEREO_LEVELS)]
                messages.extend(image(side, seq, 1, level=level)[0] for side, level in enumerate(levels))
            messages.append(tracker_gaze(seq, 0, x_fixed=(tick - FRAMES // 2) * 65536 // FRAMES)[0])
            for message in messages:
                raw = bytearray(message.encode(backend='python'))
                offset = raw.index(stamp_field) + len(stamp_field)
                struct.pack_into('>Q', raw, offset, 900000 + tick * 1000000 // FPS)
                capture.write(struct.pack('<I', len(raw)))
                capture.write(raw)


def stats(values):
    ordered = sorted(values)
    return {'samples':len(values), 'mean':statistics.fmean(values),
            'median':statistics.median(values), 'p95':ordered[math.ceil(.95*len(values))-1],
            'max':ordered[-1]}


def duration_hz(times):
    return (len(times)-1) * 1e9 / (times[-1]-times[0])


def summarize(data, observed, module, peer_connected, initialized_ns):
    rows = data['times']
    if (len(rows) != FRAMES or not all(a <= b <= c <= d <= e for a,b,c,d,e in rows)
            or not data['producer']['shutdown_acknowledged']):
        raise AssertionError('Cadence run did not publish every source tick in order')
    due = [r[0] for r in rows]
    if due != [due[0] + i*1_000_000_000//FPS for i in range(FRAMES)]:
        raise AssertionError('Synthetic input schedule drifted')
    if not module.report()['passed'] or not peer_connected or len(module.matched) < 2:
        raise AssertionError(module.report())
    def delays(pairs, a, b):
        return stats([(r[b]-r[a])/1e6 for r in pairs])

    # Ticks later than the current one whose release time had already elapsed
    # when usbfs exposed the current tick's first transfer to the producer.
    backlog = [max(0, min(FRAMES - 1, (r[1]-due[0])*FPS//1_000_000_000) - i)
               for i,r in enumerate(rows)]
    published = [r[-1] for r in rows]
    end_ns = published[-1]
    return {
        'source_duration_seconds':FRAMES/FPS, 'gaze_rate_hz':FPS, 'stereo_pairs_per_second':FPS/2,
        'producer':data['producer'], 'visible_publication_hz':duration_hz(published),
        'schedule_to_first_usb_read_ms':delays(rows,0,1),
        'first_usb_read_to_gaze_read_ms':delays(rows,1,2),
        'gaze_read_to_frame_header_ms':delays(rows,2,3),
        'gaze_read_to_frame_header_changed_image_ms':delays(rows[::2],2,3),
        'gaze_read_to_frame_header_reused_image_ms':delays(rows[1::2],2,3),
        'schedule_to_verified_visible_publication_ms':delays(rows,0,4),
        'published_more_than_one_gaze_interval_late':sum((row[4]-row[0])*FPS > 1e9 for row in rows),
        'future_gaze_ticks_already_due_at_first_read':stats(backlog),
        'last_visible_publication_ms_after_its_due_time':(end_ns-due[-1])/1e6,
        'module':{'connection_to_standalone_host_observed':peer_connected,
                  'tracking':module.report(), 'distinct_fresh_frames_observed_by_sampler':len(observed),
                  'distinct_fresh_sequences_matched_to_unified_updates':len(module.matched),
                  'available_seconds_after_observed_initialization':(end_ns-initialized_ns)/1e9,
                  'header_timestamp_to_external_observation_ms':stats(list(observed.values()))},
    }


def measure(hosted_predictors=False):
    # The synthetic kernel is built from the same locked source as sranipal-eye.
    os.environ['SRANIPAL_TEST_ACQUISITION_PROFILE'] = 'release'
    cpus = set(sorted(os.sched_getaffinity(0))[:4])
    os.sched_setaffinity(0, cpus)
    exe = fixture_binary()
    trial = ModuleTrial()
    observed = {}
    peer_connected = False
    initialized_ns = None
    selected_after = None
    checked_projections = []
    camera_samples = []
    with tempfile.TemporaryDirectory(prefix='srl-native-cadence-') as temp:
        root = Path(temp)
        make_input(root)
        (root / 'assets-path').write_text(str(ASSETS))
        frames = root / 'frames'
        reader = root / 'module'
        reader.mkdir(mode=0o700)
        with standalone_host(frames) as (host, (master, _)), closing(WireClient(master, os.getpid())) as control:
            os.link(frames / 'eye.ports', reader / 'eye.ports')
            env = dict(os.environ, SRANIPAL_TEST_ACQUISITION_EXCHANGE=temp)
            with (root / 'log').open('wb') as log, subprocess.Popen(
                    [exe, '--ignored','--exact',FIXTURE], env=env, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT) as producer:
                try:
                    stop = time.monotonic() + 63
                    previous = None
                    while producer.poll() is None and time.monotonic() < stop:
                        frame = read_live_frame('eye',directory=frames,skip_identity=previous)
                        if frame is not None:
                            previous = frame.identity
                            observed[frame.data.frame_sequence] = frame.age_ns / 1e6
                            if selected_after is None:
                                if control.register() != 0:
                                    raise AssertionError('Could not register SDK lifecycle measurement client')
                                camera_handle, handles = start_predictors(control)
                                if hosted_predictors:
                                    for handle in handles.values():
                                        if control.request(20, handle, 0, 0, payload=b'\x00')[0]:
                                            raise AssertionError('Could not select the private SDK numerical branch')
                                selected_after = frame.data.frame_sequence
                            elif frame.data.frame_sequence >= (len(checked_projections) + 1) * 240:
                                status, metadata = control.output(camera_handle, [1, 2])
                                if status or len(metadata) != 8:
                                    raise AssertionError(f'Could not read the SDK camera metadata: {status}')
                                camera_seq, camera_ms = struct.unpack('<ii', metadata)
                                if camera_samples and camera_seq <= camera_samples[-1]['sequence']:
                                    raise AssertionError('SDK camera stopped advancing during acquisition')
                                camera_samples.append(dict(sequence=camera_seq, timestamp_ms=camera_ms))
                                branches = current_predictions(frames)
                                tag = 1 if hosted_predictors else 0
                                if set(branches) != {12, 14} or any(b[2] != tag for b in branches.values()):
                                    raise AssertionError('Both scheduled SDK branches must publish their selected mode')
                                checked_projections.append({k: b[3] for k, b in branches.items()})
                            trial.observe(frame)
                            if trial.child is None:
                                trial.start(reader)
                        if trial.child is not None:
                            trial.poll()
                            if trial.initialized and initialized_ns is None:
                                initialized_ns = time.monotonic_ns()
                            if trial.initialized and not peer_connected:
                                peer_connected = connected_to_host(host.pid, trial.child.pid, master)
                        time.sleep(.001)
                finally:
                    if producer.poll() is None:
                        producer.kill()
                        producer.wait()
                    trial.close()
            if producer.returncode != 0:
                raise AssertionError((root / 'log').read_text())
        if len(checked_projections) < 5:
            raise AssertionError('SDK predictor outputs did not span the run')
        result = summarize(json.loads((root / 'cadence.json').read_text()), observed, trial, peer_connected, initialized_ns)
        if sorted(p.name for p in reader.iterdir()) != ['eye.ports']:
            raise AssertionError('Module gained access to frame files')
    return dict(
        scope='Precomputed synthetic stereo transfers available on a monotonic schedule to the production USB loop. '
              'Poll retains overdue input without simulating a hardware queue limit or bus drops. '
              'Frame visibility is measured immediately after publication by the producer test callback. '
              'Fresh module observations also depend on the external sampler and application polling.',
        sdk_camera_samples=camera_samples,
        hosted_predictors={'scheduled_versions': [1,2], 'explicit_normal_selection': hosted_predictors, 'selection_after_sequence': selected_after,
                           'verified_module_projection_sequences': checked_projections},
        hardware_tested=False, cargo_profile='release', cpu_affinity=sorted(cpus),
        input={'grayscale_pixels_per_eye':[200,200], 'changing_stereo_patterns':len(STEREO_LEVELS)},
        platform={'machine':platform.machine(), 'kernel':platform.release()},
        sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in
                (exe,DEFAULT_HOST,MODULE,MODULE.with_name('libSRanipal.so'),APPLICATION/'VRCFaceTracking.ModuleProcess')},
        result=result,
    )


if __name__ == '__main__':
    if sys.argv[1:] not in (['--report'], ['--report', '--hosted-predictors']):
        raise SystemExit('Run with --report [--hosted-predictors] for a 12-second synthetic trial')
    print(json.dumps(measure(hosted_predictors='--hosted-predictors' in sys.argv), indent=2))
