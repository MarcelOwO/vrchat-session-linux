"""Exercise lost calibration writes/replies through the SDK and synthetic usbfs."""
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from test_rust_eye_acquisition import fixture_binary
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, ask
from test_standalone_usb_calibration import captured, client_and_host, native_tracker, result, wait_for


def advancing_gaze(check, peer):
    def sample():
        frame = ask(peer, 'gaze')
        return frame if frame[0] == 0 else None

    first = wait_for(sample)

    def moved():
        frame = sample()
        return frame if frame and frame[1] > first[1] else None

    last = wait_for(moved)
    check.assertGreater(last[1], first[1])
    return [first, last]


def check_retired(check, root, peer, handle):
    check.assertFalse((root / 'frames/eye.frame').exists())
    check.assertFalse((root / 'frames/eye-calibration.sock').exists())
    check.assertEqual(ask(peer, 'acquire'), [1025, -33])
    check.assertEqual(ask(peer, f'send {handle} 8'), 1025)


def restart_and_verify(check, root, peer, previous_handle):
    # Preserve the private handle database and the same SDK host. Give the
    # returning simulated kernel a fresh device and transfer audit.
    old = root / 'first-generation'
    old.mkdir()
    for name in ('producer.log', 'device-result.json', 'stop', 'hold', 'unplug', 'frequency'):
        path = root / name
        if path.exists():
            path.rename(old / name)
    for path in root.glob('request-*.bin'):
        path.rename(old / path.name)
    with native_tracker(root, 'restart'):
        code, handle = ask(peer, 'acquire')
        check.assertEqual(code, 0)
        check.assertGreater(handle, previous_handle)
        check.assertEqual(ask(peer, f'send {previous_handle} 8'), 1025)
        check.assertEqual(ask(peer, f'release {previous_handle}'), 1025)
        gaze = advancing_gaze(check, peer)
        check.assertEqual(captured(root), [])
        check.assertEqual(ask(peer, f'release {handle}'), 0)
    report = json.loads((root / 'device-result.json').read_text())
    opcodes = [w.opcode for w in captured(root)]
    check.assertEqual(opcodes, [1230])  # acknowledged unsubscribe only
    check.assertTrue(report['shutdown_acknowledged'])
    check.assertFalse(report['calibration_session_unresolved'])
    check_retired(check, root, peer, handle)
    return dict(handle=handle, refused_handle=previous_handle, gaze=gaze,
                wire_opcodes=opcodes, device=report)


def trial(check, scenario):
    with tempfile.TemporaryDirectory(prefix='srl-sdk-loss-') as tmp:
        root = Path(tmp)
        observation = {}
        with client_and_host(root) as peer:
            with native_tracker(root, scenario):
                check.assertEqual(ask(peer, 'start'), 0)
                status, handle = ask(peer, 'acquire')
                check.assertEqual(status, 0)
                check.assertGreater(handle, 0)
                if scenario == 'queued-start':
                    # Wait for a profile read to occupy the USB transaction.
                    (root / 'hold').touch()
                    (root / 'changed-profile').touch()
                    wait_for(lambda: (root / 'request-8.bin').is_file())
                    check.assertEqual([w.opcode for w in captured(root)], [1100])
                if scenario == 'pending-stop':
                    check.assertEqual(ask(peer, f'send {handle} 8'), 0)
                    check.assertEqual(result(peer, handle), [1, 0])
                (root / 'hold').touch()
                command = 12 if scenario == 'pending-stop' else 8
                check.assertEqual(ask(peer, f'send {handle} {command}'), 0)
                wait_for(lambda: (root / ('request-9.bin' if command == 12 else 'request-8.bin')).is_file())
                if scenario != 'write-loss':
                    check.assertEqual(ask(peer, f'result {handle}'), [0, 13])
                    observation['gaze_while_pending'] = advancing_gaze(check, peer)
                if scenario == 'timeout':
                    check.assertEqual(result(peer, handle), [1, 319])
                    # Deliver the actual reply after the device deadline.
                    (root / 'hold').unlink()
                    observation['gaze_after_timeout'] = advancing_gaze(check, peer)
                    check.assertEqual(ask(peer, f'result {handle}'), [0, 13])
                    check.assertEqual(ask(peer, f'release {handle}'), 1017)
                    observation['sdk_timeout'] = 319
                elif scenario != 'write-loss':
                    (root / 'unplug').touch()
                if scenario != 'timeout':
                    wait_for(lambda: (root / 'device-result.json').is_file())

            report = json.loads((root / 'device-result.json').read_text())
            first_opcodes = [w.opcode for w in captured(root)]
            expected = {'queued-start': [1100], 'timeout': [1010], 'write-loss': [1010],
                        'pending-start': [1010], 'pending-stop': [1010, 1020]}
            check.assertEqual(first_opcodes, expected[scenario])
            check.assertEqual(report['calibration_session_unresolved'], scenario != 'queued-start')
            check.assertFalse(report['shutdown_acknowledged'])
            if scenario == 'timeout':
                check.assertIn('unresolved', report['error'])
            elif scenario == 'write-loss':
                check.assertEqual(report['outcome'], 'error')
                check.assertIn('eye USB Io', report['error'])
            else:
                check.assertEqual(report['outcome'], 'disconnected')
            check_retired(check, root, peer, handle)
            if scenario == 'pending-start':
                observation['explicit_restart'] = restart_and_verify(check, root, peer, handle)
            check.assertEqual(ask(peer, 'close'), 0)

        return dict(scenario=scenario, wire_opcodes=first_opcodes, device=report, **observation)


SCENARIOS = ('queued-start', 'timeout', 'write-loss', 'pending-start', 'pending-stop')


@unittest.skipUnless(DEFAULT_HOST.is_file() and SDK.is_file() and shutil.which('cargo'),
                     'Build the native SDK and standalone host')
class CalibrationLossTests(unittest.TestCase):
    def test_calibration_retirement_and_replacement(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                trial(self, scenario)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps({
            'hardware_tested': False,
            'scope': 'Ports-only Linux SDK, standalone Rust host, synthetic usbfs',
            'runs': [trial(unittest.TestCase(), s) for s in SCENARIOS],
            'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in (SDK, DEFAULT_HOST, fixture_binary())},
        }, indent=2))
    else:
        unittest.main()
