"""Calibrate a synthetic USB tracker through the two native Linux processes and the public SDK."""
from contextlib import ExitStack, contextmanager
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

from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
from sranipal_linux.tobii_commands import calibration_apply, calibration_point, calibration_point_from_htc, lens_configuration, lens_vectors_from_ipd
from sranipal_linux.tobii_protocol import decode_service_message
from test_rust_eye_acquisition import fixture_binary
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, ask, receive, standalone_host, stop_client

FIXTURE = 'eye_stream::driver::tests::usb::acquisition::calibration::calibration_for_external_reader'


def wait_for(get, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = get()
        if value:
            return value
        time.sleep(.003)
    raise TimeoutError('Timed out waiting for the simulated calibration tracker')


@contextmanager
def native_tracker(root, scenario='five-target', *, ready_file=None):
    root = Path(root)
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    (root / 'scenario').write_text(scenario)
    frames = root / 'frames'
    env = dict(os.environ, SRANIPAL_TEST_ACQUISITION_EXCHANGE=str(root))
    with (root / 'producer.log').open('w') as log, subprocess.Popen(
            [fixture_binary(), '--ignored', '--exact', FIXTURE], env=env, stdout=log, stderr=subprocess.STDOUT) as p:
        def ready():
            if p.poll() is not None:
                raise AssertionError((root / 'producer.log').read_text())
            if ready_file is not None:
                return (root / ready_file).is_file()
            return (frames / 'eye-calibration.sock').is_socket() and (frames / 'eye.frame').exists()
        try:
            wait_for(ready, seconds=12)
            yield
        finally:
            (root / 'stop').touch()
            try:
                code = p.wait(timeout=12)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                raise
        if code or not (root / 'device-result.json').is_file():
            raise AssertionError((root / 'producer.log').read_text())


@contextmanager
def client_and_host(root):
    with ExitStack() as stack:
        frames = root / 'frames'
        stack.enter_context(standalone_host(frames))
        client_dir = root / 'client'
        client_dir.mkdir(mode=0o700)
        os.link(frames / 'eye.ports', client_dir / 'eye.ports')
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(HOME=str(root), XDG_RUNTIME_DIR=str(root), SRANIPAL_LINUX_FRAME_DIR=str(client_dir),
                   SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_EYE_ENABLED='1')
        peer = subprocess.Popen([sys.executable, Path(__file__).with_name('test_standalone_calibration_controls.py'),
                                 '--client'], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        stack.callback(stop_client, peer)
        if receive(peer) != 'ready':
            raise AssertionError('SDK probe did not start')
        yield peer
        if list(client_dir.iterdir()) != [client_dir / 'eye.ports']:
            raise AssertionError('Unexpected direct access to a producer file')


def result(peer, handle):
    def poll():
        seen = ask(peer, f'result {handle}')
        return None if seen == [0, 13] else seen
    return wait_for(poll)


def captured(root):
    return [decode_service_message(p.read_bytes(), backend='python')
            for p in sorted(root.glob('request-*.bin'), key=lambda p: int(p.stem.split('-')[1]))]


def lifecycle(check, scenario):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        archive = root / 'profiles' / (hashlib.sha256(b'unit').hexdigest() + '.json')
        saved = b'serial-bound previous calibration'
        if scenario == 'restore':
            archive.parent.mkdir(mode=0o700)
            CalibrationArchive('unit', saved, 91).save(archive)
        with client_and_host(root) as peer:
            with native_tracker(root, scenario):
                check.assertEqual(ask(peer, 'start'), 0)
                status, handle = ask(peer, 'acquire')
                check.assertEqual(status, 0)
                check.assertGreater(handle, 0)
                check.assertEqual(ask(peer, 'acquire'), [1017, -33])
                check.assertEqual(ask(peer, f'release {handle-1}'), 1025)
                cmds = [(7, (.0625,), 0), (8, (), 0), (9, (), 0)]
                cmds.append((10, WINDOWS_FIVE_TARGETS[0], 1026))
                cmds.extend((10, target, 0) for target in WINDOWS_FIVE_TARGETS)
                cmds.extend([(11, (), 0), (12, (), 0)])
                for index, (cmd, values, error) in enumerate(cmds):
                    if cmd == 8:
                        (root / 'hold').touch()
                    check.assertEqual(ask(peer, f"send {handle} {cmd} " + ' '.join(map(str, values))), 0)
                    if cmd == 8:
                        wait_for(lambda: (root / f'request-{8+index}.bin').exists())
                        check.assertEqual(ask(peer, f'result {handle}'), [0, 13])
                        check.assertEqual(ask(peer, f'release {handle}'), 1017)
                        before = ask(peer, 'gaze')
                        def moved():
                            sample = ask(peer, 'gaze')
                            return sample if sample[0] == 0 and sample[1] > before[1] and sample[2] != before[2] else None
                        after = wait_for(moved)
                        check.assertEqual(before[0], 0)
                        check.assertEqual(ask(peer, f'result {handle}'), [0, 13])
                        (root / 'hold').unlink()
                    check.assertEqual(result(peer, handle), [1, error], f'command {cmd}')
                    check.assertEqual(ask(peer, f'result {handle}'), [0, 13])
                check.assertEqual(ask(peer, f'release {handle}'), 0)
                code, second = ask(peer, 'acquire')
                check.assertEqual(code, 0)
                check.assertGreater(second, handle)
                check.assertEqual(ask(peer, f'release {handle}'), 1025)
                check.assertEqual(ask(peer, f'release {second}'), 0)
            check.assertEqual(ask(peer, 'acquire'), [1025, -33])
            check.assertEqual(ask(peer, 'close'), 0)
        writes = captured(root)
        followup = 1110 if scenario == 'restore' else 1100
        check.assertEqual([w.opcode for w in writes], [1470, 1010, 1060] + [1031]*6 + [1070, 1020, followup, 1230])
        check.assertEqual([w.message_id for w in writes], list(range(8, 8+len(writes))))
        check.assertEqual(writes[0].payload, lens_configuration(1, *lens_vectors_from_ipd(.0625, backend='python'), backend='python').payload)
        for w, target in zip(writes[3:9], [WINDOWS_FIVE_TARGETS[0], *WINDOWS_FIVE_TARGETS], strict=True):
            expected = calibration_point(1, calibration_point_from_htc(target, backend='python'), backend='python')
            check.assertEqual(w.payload, expected.payload)
        if scenario == 'restore':
            check.assertEqual(writes[-2].payload, calibration_apply(1, saved, backend='python').payload)
        archived = CalibrationArchive.load(archive, device_identity='unit')
        check.assertEqual((archived.profile_id, archived.blob),
                          (91, saved) if scenario == 'restore' else (45, b'native tracker calibration'))
        report = json.loads((root / 'device-result.json').read_text())
        check.assertTrue(report['shutdown_acknowledged'])
        check.assertFalse(report['calibration_session_unresolved'])
        check.assertFalse((root / 'frames/eye.frame').exists())
        check.assertFalse((root / 'frames/eye-calibration.sock').exists())
        return {'scenario':scenario, 'device':report, 'usb_opcodes':[w.opcode for w in writes],
                'gaze_while_start_was_pending':[before,after], 'archive_id': archived.profile_id,
                'five_target_coordinates_verified':True, 'rejected_point_sdk_status':1026,
                'usb_request_sha256':hashlib.sha256(b''.join(w.encode(backend='python') for w in writes)).hexdigest()}


@unittest.skipUnless(SDK.is_file() and DEFAULT_HOST.is_file() and shutil.which('cargo'), 'Build the Linux SDK and standalone host')
class NativeCalibrationTests(unittest.TestCase):
    def test_stop_reported_inactive_returns_sdk_error_and_accepts_a_new_handle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / 'profiles' / (hashlib.sha256(b'unit').hexdigest() + '.json')
            archive.parent.mkdir(mode=0o700)
            saved = CalibrationArchive('unit', b'previous calibration', 91)
            saved.save(archive)
            with client_and_host(root) as peer, native_tracker(root, 'stop-already-inactive'):
                self.assertEqual(ask(peer, 'start'), 0)
                handles = []
                for _ in range(2):
                    status, handle = ask(peer, 'acquire')
                    self.assertEqual(status, 0)
                    handles.append(handle)
                    self.assertEqual(ask(peer, f'send {handle} 8'), 0)
                    self.assertEqual(result(peer, handle), [1, 0])
                    self.assertEqual(ask(peer, f'send {handle} 12'), 0)
                    self.assertEqual(result(peer, handle), [1, 1026])
                    self.assertEqual(ask(peer, f'result {handle}'), [0, 13])
                    self.assertEqual(ask(peer, f'release {handle}'), 0)
                self.assertGreater(handles[1], handles[0])
                self.assertEqual(ask(peer, 'gaze')[0], 0)
                self.assertEqual(ask(peer, 'close'), 0)
            self.assertEqual([w.opcode for w in captured(root)], [1010, 1020, 1010, 1020, 1230])
            self.assertEqual(CalibrationArchive.load(archive, device_identity='unit'), saved)

    def test_five_targets_and_stop_time_profile_maintenance(self):
        for scenario in ('five-target', 'restore'):
            with self.subTest(scenario=scenario):
                lifecycle(self, scenario)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps({'hardware_tested':False, 'scope':'Compiled Linux SDK, standalone Rust host and native acquisition on simulated usbfs',
                          'runs':[lifecycle(unittest.TestCase(), mode) for mode in ('five-target','restore')],
                          'sha256':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (SDK, DEFAULT_HOST, fixture_binary())}}, indent=2))
    else:
        unittest.main()
