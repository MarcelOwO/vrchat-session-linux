"""Replay the Python eye service's profile changes and Stop replies through the native device owner."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import envelope, inner
from test_eye_session import blob, uint
from test_native_launch_calibration import SimulatedCalibrationTracker
from test_rust_eye_acquisition import fixture_binary

FIXTURE = 'eye_calibration::profile::tests::replay::profile_dispatcher_for_external_comparison'
OUTCOME = {'acknowledged': 1, 'rejected': 2, 'unchanged': 9}
CASES = ('notification-before-stop-ack', 'notification-after-stop-ack', 'retrieve-rejected',
         'restore-accepted', 'restore-rejected', 'corrupt-lookup', 'missing-device-id', 'zero-local-missing-device-id')


def stored(path):
    return list(path.read_bytes()) if path.is_file() else None


class PlatformTrace:
    def __init__(self, check, tracker, local):
        self.check = check
        self.tracker = tracker
        self.local = local
        self.control = tracker.service.enable_calibration_control(restore_profile=local)
        self.handle = self.control.initial()
        self.steps = []
        self.observed = []
        self.writes = []
        self.start_count = len(tracker.transport.writes)

    def step(self, *, packets=(), command=None, file=None):
        if file is not None:
            self.local.path.write_bytes(file)
        if command == 16:
            self.control.restore_local(self.handle)
        elif command is not None:
            self.control.send(self.handle, command)
        if packets:
            self.tracker.transport.reads.append(envelope(b''.join(packets)))
        # Pump at constant simulated time until local work has reached the next
        # device request or command result. No USB reply is synthesized here.
        for _ in range(3):
            self.tracker.step()
        transfers = self.tracker.transport.writes[self.start_count:]
        self.writes.extend(transfers)
        self.start_count += len(transfers)
        result = self.control.result(self.handle, consume=True)
        encoded = None if result is None else (
            [OUTCOME[result.outcome], result.device_status, result.htc_error, result.followup_status])
        self.steps.append({'command': command, 'file': list(file) if file is not None else None,
                           'packets': [list(p) for p in packets]})
        self.observed.append({'writes': [list(w) for w in transfers], 'archive': stored(self.local.path),
                              'result': encoded})
        return encoded

    def reply(self, opcode, body=b'', status=0):
        last = decode_service_message(self.writes[-1][8:], backend='python')
        self.check.assertEqual(last.opcode, opcode)
        return inner(0x52, last.message_id, opcode, body, status)


def notification(id):
    return inner(0x4e, 0, 3220, uint(id))


def python_case(check, root, case):
    root.mkdir()
    with ExitStack() as resources:
        resources.enter_context(patch.dict(os.environ, HOME=str(root), XDG_STATE_HOME=str(root),
                                           XDG_RUNTIME_DIR=str(root), SRANIPAL_LINUX_FRAME_DIR=str(root/'frames'),
                                           SRANIPAL_LINUX_WIRE='python'))
        local = LocalCalibrationProfile.for_device('serial')
        local.path.parent.mkdir(parents=True)
        local_id = 0 if case == 'zero-local-missing-device-id' else 1
        CalibrationArchive('serial', b'initial', local_id).save(local.path)
        original = local.path.read_bytes()
        tracker = SimulatedCalibrationTracker(check, startup_calibration='off')
        resources.enter_context(tracker.service)
        tracker.start()
        trace = PlatformTrace(check, tracker, local)
        initial = () if case in ('missing-device-id', 'zero-local-missing-device-id') else (notification(1),)
        trace.step(file=original, packets=initial)
        trace.step(command=8)
        first = decode_service_message(trace.writes[0][8:], backend='python').message_id
        check.assertEqual(trace.step(packets=[trace.reply(1010)]), [1, 0, 0, None])
        trace.step(command=12)
        stop = trace.reply(1020)
        if case.startswith('notification-') or case == 'retrieve-rejected':
            change = notification(7)
            packets = (change, stop) if case == 'notification-before-stop-ack' else (stop, change)
            check.assertIsNone(trace.step(packets=packets))
            check.assertEqual(local.path.read_bytes(), original)
            if case == 'retrieve-rejected':
                result = trace.step(packets=[trace.reply(1100, status=0x20000508)])
                check.assertEqual(result, [2, 0, None, None])
                check.assertEqual(local.path.read_bytes(), original)
            else:
                # Both orderings must discard the stale 1100 bytes before any
                # archive replacement, including when the new ID follows its ACK.
                stale = trace.reply(1100, blob(b'obsolete'))
                new = notification(8)
                packets = (new, stale) if case == 'notification-before-stop-ack' else (stale, new)
                check.assertIsNone(trace.step(packets=packets))
                check.assertEqual(local.path.read_bytes(), original)
                result = trace.step(packets=[trace.reply(1100, blob(b'latest'))])
                check.assertEqual(result, [1, 0, 0, None])
                check.assertEqual(CalibrationArchive.load_bound(local.path), CalibrationArchive('serial', b'latest', 8))
        elif case.startswith('restore-'):
            replacement = root/'replacement.json'
            CalibrationArchive('serial', b'restore me', 3).save(replacement)
            check.assertIsNone(trace.step(file=replacement.read_bytes(), packets=[stop]))
            raw = 0 if case == 'restore-accepted' else 0x20000508
            result = trace.step(packets=[trace.reply(1110, status=raw)])
            check.assertEqual(result, [1, 0, 0 if raw == 0 else 1026, raw])
        elif case == 'corrupt-lookup':
            result = trace.step(file=b'{broken', packets=[stop])
            check.assertEqual(result, [1, 0, 0, None])
        elif case == 'zero-local-missing-device-id':
            result = trace.step(packets=[stop])
            check.assertEqual(result, [1, 0, 0, None])
            check.assertEqual(trace.step(command=16), [9, None, None, None])
            check.assertEqual(local.path.read_bytes(), original)
            check.assertEqual(len(trace.writes), 2)  # Only Start and Stop.
        else:
            result = trace.step(packets=[stop])
            check.assertEqual(result, [2, 0, None, None])
        summary = {'usb_opcodes': [decode_service_message(w[8:], backend='python').opcode for w in trace.writes],
                   'wire_sha256': hashlib.sha256(b''.join(trace.writes)).hexdigest(),
                   'final_archive_sha256': hashlib.sha256(local.path.read_bytes()).hexdigest(),
                   'stop_outcome_raw_htc_followup': result, 'compared_boundaries': len(trace.steps)}
        return {'id': first, 'steps': trace.steps}, trace.observed, summary


def verify(check):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        script, expected, summary = [], [], {}
        for case in CASES:
            steps, rows, results = python_case(check, root/case, case)
            script.append(steps)
            expected.append(rows)
            summary[case] = results
        (root/'input.json').write_text(json.dumps(script))
        binary = fixture_binary()
        result = subprocess.run([binary, '--ignored', '--exact', FIXTURE],
                                env=dict(os.environ, SRANIPAL_TEST_PROFILE_TRACE=temp),
                                capture_output=True, text=True, timeout=30)
        check.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        observed = json.loads((root/'observed.json').read_text())
        check.assertEqual(len(observed), len(expected))
        for case, actual, reference in zip(CASES, observed, expected):
            with check.subTest(case=case):
                check.assertEqual(len(actual), len(reference))
                for index, (a, b) in enumerate(zip(actual, reference)):
                    for field in ('writes', 'archive', 'result'):
                        check.assertEqual(a[field], b[field], f'{case} step {index}: {field}')
        return {'scope': 'Python platform eye service versus native device owner consuming the same simulated '
                         'USB batches, comparing every transfer, archive and calibration result at each boundary.',
                'hardware_tested': False, 'fixture_sha256': hashlib.sha256(binary.read_bytes()).hexdigest(),
                'trials': summary}


@unittest.skipUnless(shutil.which('cargo'), 'Install Cargo to build the native device fixture')
class NativeProfileDispatcherTests(unittest.TestCase):
    def test_profile_transfers_archives_and_stop_results_match_python(self):
        verify(self)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(verify(unittest.TestCase()), indent=2))
    else:
        unittest.main()
