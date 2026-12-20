"""Compare the standalone Rust eye supervisor and Python through a persistent SDK client."""
from contextlib import ExitStack
import ctypes as C
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.frames import EyeData, EyeDataV2
from test_rust_eye_acquisition import fixture_binary
from test_rust_eye_discovery_service import scenario, usb
from test_rust_eye_replay import gaze
from test_rust_wearable_startup import LIBRARY

FIXTURE = 'eye_stream::driver::tests::usb::acquisition::supervision::reenumeration_for_external_reader'


@enrolled_eye_sdk
def native_trial(check, replacement, *, samples_per_generation=1, observer=None):
    with tempfile.TemporaryDirectory(prefix='srl-native-supervisor-') as directory, ExitStack() as stack:
        root = Path(directory)
        frames = root / 'frames'
        sysfs = root / 'sys'
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(XDG_RUNTIME_DIR=directory, XDG_STATE_HOME=directory, SRANIPAL_LINUX_FRAME_DIR=str(frames),
                   SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_TEST_ACQUISITION_EXCHANGE=directory)
        binary = fixture_binary()
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        sdk = C.CDLL(str(LIBRARY))
        getters = [(0, sdk.GetEyeData, EyeData), (2, sdk.GetEyeData_v2, EyeDataV2)]
        count = samples_per_generation
        check.assertIn(count, range(1, 33))
        (root/'samples-per-generation').write_text(str(count))
        rays = {base+i: start + i/256 for base, start in [(41, -.5), (73, .75)] for i in range(count)}
        for seq, x in rays.items():
            (root/f'{seq}.usb').write_bytes(gaze(seq, 0, x_fixed=int(x * 65536))[0].encode())
        if replacement:
            (root/'replacement').touch()
        logfile = root/'native.log'
        with logfile.open('wb') as log, subprocess.Popen(
                [binary, '--ignored', '--exact', FIXTURE], stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, env=env) as child:
            def wait_for(event):
                until = time.monotonic() + 15
                while not (root/f'ready-{event}').exists():
                    if child.poll() is not None:
                        raise AssertionError(f'Producer exited before {event}: {logfile.read_text()}')
                    if time.monotonic() > until:
                        raise TimeoutError(f'No native {event}: {logfile.read_text()}')
                    time.sleep(.002)

            def acknowledge(event):
                (root/f'consumed-{event}').touch()

            sequences, missing = [], []

            def read_gaze(seq):
                wait_for(f'gaze-{seq}')
                for kind, getter, structure in getters:
                    if not sequences:
                        check.assertEqual(sdk.Initial(kind, None), 0)
                        stack.callback(sdk.Release, kind)
                    data = structure()
                    check.assertEqual(getter(C.byref(data)), 0)
                    check.assertEqual(data.frame_sequence, seq)
                    check.assertEqual(data.verbose.left.direction.x, rays[seq])
                    check.assertEqual(data.verbose.right.direction.x, -rays[seq])
                sequences.append(seq)
                if observer is not None:
                    observer.frame(frames, seq)

            def no_current_frame():
                check.assertFalse((frames/'eye.frame').exists())
                statuses = [getter(C.byref(structure())) for _, getter, structure in getters]
                check.assertEqual(statuses, [13, 13])
                return statuses

            def hold_last_gaze(first):
                last = first + count - 1
                for seq in range(first, last):
                    read_gaze(seq)
                    acknowledge(f'gaze-{seq}')
                read_gaze(last)
                return f'gaze-{last}'

            try:
                last = hold_last_gaze(41)
                # The returning USB path is allowed to change its device
                # number. Keep a different tracker on the same hub throughout.
                shutil.rmtree(sysfs/'bus/usb/devices/2-3.4')
                (usb(sysfs, '2-3.5', 10)/'busnum').write_text('2')
                acknowledge(last)
                for attempt in (1, 2):
                    wait_for(f'gap-{attempt}')
                    missing.append(no_current_frame())
                    with (frames/'.eye.lock').open('rb') as lock:
                        with check.assertRaises(BlockingIOError):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if observer is not None and attempt == 1:
                        observer.gap(frames, 'disconnected')
                    if attempt == 2:
                        (usb(sysfs, '2-3.4', 19)/'busnum').write_text('2')
                    acknowledge(f'gap-{attempt}')
                if not replacement:
                    last = hold_last_gaze(73)
                    (root/'stop').touch()
                    acknowledge(last)
                code = child.wait(timeout=10)
            finally:
                if child.poll() is None:
                    child.kill()
            check.assertEqual(code, 0, logfile.read_text())
        no_current_frame()
        if observer is not None:
            observer.gap(frames, 'after_rejection' if replacement else 'after_shutdown')
        with (frames/'.eye.lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = json.loads((root/'result.json').read_text())
        attempts, report = result['attempts'], result['report']
        check.assertEqual(attempts[0]['outcome'], 'disconnected')
        check.assertTrue(attempts[1]['usb_missing'])
        check.assertEqual(attempts[2]['outcome'], 'error' if replacement else 'stopped')
        check.assertEqual([a['nodes'] for a in attempts],
                          [['/dev/bus/usb/002/007'], [], ['/dev/bus/usb/002/019']])
        check.assertEqual([a['closes'] for a in attempts], [1, 0, 1])
        check.assertEqual(report['reconnect_attempts'], 2)
        check.assertEqual(report['total_frames_published'], len(sequences))
        if replacement:
            check.assertIn('serial does not match', report['error'])
            check.assertEqual([op for _, op in attempts[-1]['requests']], [1000, 1600, 1420])
        else:
            check.assertTrue(report['shutdown_acknowledged'])
            check.assertIsNone(report['error'])
        return dict(sdk_sequences=sequences, sdk_during_disconnect=[v2 for _, v2 in missing],
                    gap_status_by_sdk=dict(v1=[v1 for v1, _ in missing], v2=[v2 for _, v2 in missing]),
                    opened_nodes=[p for a in attempts for p in a['nodes']],
                    replacement_serial_rejected=replacement, same_sdk_registration=True,
                    all_transports_closed=True, sdk_versions=[1, 2],
                    exclusive_writer_during_both_gaps=True,
                    returning_device_request_opcodes=[op for _, op in attempts[-1]['requests']],
                    reconnect_attempts=report['reconnect_attempts'])


def compare():
    check = unittest.TestCase()
    results = {}
    for name, replacement in [('original_returns', False), ('different_serial_at_original_port', True)]:
        reference = scenario(check, 'python', replacement, str(LIBRARY))
        tested = native_trial(check, replacement)
        for key in ('sdk_sequences', 'sdk_during_disconnect', 'same_sdk_registration',
                    'replacement_serial_rejected', 'all_transports_closed'):
            check.assertEqual(tested[key], reference[key], (name, key))
        check.assertEqual([Path(p).name for p in tested['opened_nodes']],
                          [Path(p).name for p in reference['opened_nodes']])
        results[name] = tested
    return dict(scope='Python and standalone Rust supervisors with simulated USB and a continuously registered C SDK',
                hardware_tested=False, sdk_sha256=hashlib.sha256(LIBRARY.read_bytes()).hexdigest(),
                fixture_sha256=hashlib.sha256(fixture_binary().read_bytes()).hexdigest(), trials=results)


@unittest.skipUnless(shutil.which('cargo') and LIBRARY.is_file(), 'Requires Cargo and the compiled Linux SDK')
class NativeEyeSupervisorTests(unittest.TestCase):
    def test_reconnect_and_replacement_across_sdk_registrations(self):
        compare()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(compare(), indent=2))
    else:
        unittest.main()
