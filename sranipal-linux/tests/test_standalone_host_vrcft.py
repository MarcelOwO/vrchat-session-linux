"""Replay both camera models through the standalone Rust host and an isolated VRCFT module."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_replay import EXE as EYE, capture
from test_rust_eye_replay_vrcft import FRAME_COUNT, producer_result, records, replay
from test_rust_facial_runtime import ASSETS, EXE as FACIAL, command, environment, expression_patterns, write_replay
from test_rust_facial_vrcft import APPLICATION, MODULE, result as facial_result
from test_rust_hosted_eye_prediction import STEREO_LEVELS
from test_rust_joint_prediction_vrcft import JointTrial, stop_child

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'tools'), *sys.path]):
    from standalone_host_process import DEFAULT_HOST, standalone_host


def socket_inodes(pid):
    sockets = set()
    for fd in Path(f'/proc/{pid}/fd').iterdir():
        try:
            link = os.readlink(fd)
        except FileNotFoundError:
            continue
        if link.startswith('socket:['):
            sockets.add(link[8:-1])
    return sockets


def connected_to_host(host_pid, module_pid, master):
    """Require the two ends of the same established TCP connection in the launched processes."""
    host_sockets, module_sockets = socket_inodes(host_pid), socket_inodes(module_pid)
    accepted, clients = set(), set()
    for line in Path('/proc/net/tcp').read_text().splitlines()[1:]:
        parts = line.split()
        local, remote, state, inode = parts[1], parts[2], parts[3], parts[9]
        if state != '01':
            continue
        if inode in host_sockets and int(local.split(':')[1], 16) == master:
            accepted.add((local, remote))
        if inode in module_sockets:
            clients.add((remote, local))
    return bool(accepted & clients)


def producer_pids(host):
    children = Path(f'/proc/{host.pid}/task/{host.pid}/children').read_text().split()
    expected = {EYE.resolve(): 'eye', FACIAL.resolve(): 'facial'}
    found = {}
    for pid in map(int, children):
        path = Path(f'/proc/{pid}/exe').resolve(strict=True)
        if path not in expected or expected[path] in found:
            raise AssertionError(f'Unexpected standalone host child {pid}: {path}')
        found[expected[path]] = pid
    if set(found) != {'eye', 'facial'}:
        raise AssertionError(f'Expected both native producer processes, observed {found}')
    return found


def observe(trial, directory, client_directory, host, master, active):
    observed_connection = False
    previous = {}
    counts = {'eye': 0, 'lip': 0}
    deadline = time.monotonic() + 25
    try:
        while active():
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Standalone host replay timed out: {trial.report()}')
            for kind in counts:
                frame = read_live_frame(kind, directory=directory, skip_identity=previous.get(kind))
                if frame is not None:
                    trial.observe(frame)
                    previous[kind] = frame.identity
                    counts[kind] += 1
            if trial.child is None and len(previous) == 2:
                trial.start(client_directory)
            if trial.child is not None:
                trial.poll()
                if trial.matches and not observed_connection:
                    observed_connection = connected_to_host(host.pid, trial.child.pid, master)
            time.sleep(.002)
    finally:
        trial.close()
    if list(client_directory.glob('*.frame')):
        raise AssertionError('The isolated module directory contains producer frame files')
    return dict(native_sdk_connection_observed=observed_connection, sampled_publications=counts,
                vrcft=trial.report(), matched_predictions=trial.matched_predictions())


def run(*, supervised=False):
    images = expression_patterns()
    facial_images = ([images[0]] * 24 + [images[1]] * 24) * 4
    trial = JointTrial()
    with tempfile.TemporaryDirectory(prefix='srl-standalone-replay-') as temp, ExitStack() as owned:
        directory = Path(temp)
        eye_recording, face_recording = directory/'eye.events', directory/'face.replay'
        eye_recording.write_bytes(capture(records(STEREO_LEVELS), 'htc-buffer'))
        write_replay(face_recording, facial_images)
        producer_args = (('--eye-replay', eye_recording, '--facial-replay', face_recording,
                          '--assets', ASSETS) if supervised else ())
        host, (master, _) = owned.enter_context(standalone_host(directory, producer_args=producer_args))
        client_directory = directory / 'vrcft'
        client_directory.mkdir(mode=0o700)
        os.link(directory / 'eye.ports', client_directory / 'eye.ports')
        if supervised:
            pids = producer_pids(host)
            report = observe(trial, directory, client_directory, host, master,
                             lambda: host.poll() is None)
            # The supervisor reaches EOF and reaps both children without a signal
            # from the harness. Its stdout contains just the final exit report.
            exits = json.loads(host.stdout.read())['producer_exits']
            report['supervisor'] = dict(exit=host.returncode, producer_pids=pids, producer_exits=exits,
                                        reaped=all(not Path(f'/proc/{pid}').exists() for pid in pids.values()),
                                        remaining_frames=sorted(p.name for p in directory.glob('*.frame')))
        else:
            eye = owned.enter_context(replay(directory, eye_recording, 30))
            face = subprocess.Popen(command(face_recording, directory, '--replay-fps', '32',
                                            '--version', 'both'), env=environment(directory),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True)
            owned.callback(stop_child, face)

            def active():
                if host.poll() is not None:
                    raise RuntimeError('Standalone host exited before its independently launched producers')
                return eye.poll() is None or face.poll() is None

            report = observe(trial, directory, client_directory, host, master, active)
            eye_report = producer_result(eye)
            face_report = facial_result(face)
            report['eye'] = {key: eye_report[key] for key in ('frames_published', 'model_runs', 'eof')}
            report['facial'] = {'frames_published': face_report['metrics']['frames_published'],
                                'model_runs': face_report['model_runs'], 'expected': len(facial_images)}
    return report


def verify(report):
    checks = unittest.TestCase()
    checks.assertTrue(report['native_sdk_connection_observed'], report)
    if 'supervisor' in report:
        runner = report['supervisor']
        checks.assertEqual(runner['exit'], 0)
        checks.assertEqual(runner['producer_exits'], {'eye': 0, 'facial': 0})
        checks.assertTrue(runner['reaped'])
        checks.assertEqual(runner['remaining_frames'], [])
        for count in report['sampled_publications'].values():
            checks.assertGreater(count, 1)
    else:
        checks.assertTrue(report['eye']['eof'])
        checks.assertEqual(report['eye']['frames_published'], FRAME_COUNT)
        checks.assertGreaterEqual(report['eye']['model_runs'], 3)
        checks.assertEqual(report['facial']['frames_published'], report['facial']['expected'])
        checks.assertGreater(report['facial']['model_runs'], 0)
    checks.assertTrue(report['vrcft']['passed'], report)
    checks.assertGreater(report['vrcft']['unified_jaw_open_span'], .08)
    checks.assertGreaterEqual(report['matched_predictions']['distinct_facial_vectors_with_fractional_eyelids'], 2)


@unittest.skipUnless(all(p.is_file() for p in (DEFAULT_HOST, EYE, FACIAL, MODULE,
                     MODULE.with_name('libSRanipal.so'), APPLICATION/'VRCFaceTracking.ModuleProcess')),
                     'Requires the compiled native host, replay producers, Linux SDK and VRCFaceTracking module')
class StandaloneHostTests(unittest.TestCase):
    def test_two_native_producers_reach_one_vrcft_update_through_native_host(self):
        verify(run())

    def test_host_owns_both_replay_processes_through_final_vrcft_update_and_eof(self):
        verify(run(supervised=True))


if __name__ == '__main__':
    if sys.argv[1:] in (['--report'], ['--supervised-report']):
        supervised = sys.argv[1] == '--supervised-report'
        result = run(supervised=supervised)
        verify(result)
        files = (DEFAULT_HOST, EYE, FACIAL, MODULE, MODULE.with_name('libSRanipal.so'),
                 APPLICATION/'VRCFaceTracking.ModuleProcess')
        print(json.dumps({'scope': 'Synthetic stereo eye and facial inputs consumed by separate Rust '
                          'producer binaries, standalone Rust SDK host and isolated VRCFaceTracking module. '
                          'The isolated module receives only the port announcement in its frame directory.',
                          'producer_parent': 'sranipal-host' if supervised else 'Python test harness',
                          'hardware_tested': False,
                          'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
                          'result': result}, indent=2))
    else:
        unittest.main()
