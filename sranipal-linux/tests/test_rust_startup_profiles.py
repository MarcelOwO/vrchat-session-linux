"""Compare standalone Rust and Python profile synchronization on the same scripted USB link."""
from contextlib import ExitStack
from dataclasses import dataclass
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

from sranipal_linux.calibration_results import CalibrationArchive, MAX_BLOB_BYTES
from sranipal_linux.eye_service import EyeService
from sranipal_linux.eye_session import EyeSession, EyeSessionError
from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
from sranipal_linux.tobii_link import ServiceLink
from test_eye_service_integration import FakeTransport, inner
from test_eye_session import tracker_property, uint, unit
from test_rust_eye_stream import EXE, envelope, exchange, gaze
from test_rust_wearable_startup import sdk_frames, LIBRARY

TRACE = Path(os.environ.get('SRANIPAL_TEST_EYE_STREAM', EXE))
SAVED = b'known profile\0with\xffopaque bytes'


@dataclass(frozen=True)
class Case:
    name: str
    local_id: int | None
    device_id: int | None
    profile_requests: tuple
    outcome: str
    policy: str = 'saved-profile'
    late_id: bool = False
    coalesced_id: bool = False
    failure: str = ''
    uncertain: bool = False
    blob_size: int = len(SAVED)
    refusal_status: int = 0


CASES = (
    Case('saved profile absent', None, None, (), 'preserved_device'),
    Case('zero local ID preserves headset', 0, 4, (), 'preserved_device'),
    Case('matching IDs', 7, 7, (), 'unchanged'),
    Case('changed device ID', 7, 3, (1110,), 'applied'),
    Case('maximum profile over fragmented writes', 7, 3, (1110,), 'applied', blob_size=MAX_BLOB_BYTES),
    Case('ID notification after metadata', 7, 3, (1110,), 'applied', late_id=True),
    Case('notification and premature apply reply after metadata in same read', 7, 3, (1110,), 'applied', coalesced_id=True),
    Case('zero observed device ID', 7, 0, (1110,), 'applied', late_id=True),
    Case('reference empty profile', None, 7, (1010, 1020), 'cleared', policy='reference'),
    Case('reference matching zero IDs', None, 0, (), 'unchanged', policy='reference'),
    Case('active calibration refuses restore', 7, 3, (), 'pending', failure='active'),
    Case('foreign archive rejected', 7, 3, (), 'pending', failure='foreign'),
    Case('checksum rejected', 7, 3, (), 'pending', failure='checksum'),
    Case('missing tracker profile ID', 7, None, (), 'pending', failure='wait'),
    Case('device refuses apply', 7, 3, (1110,), 'rejected', refusal_status=7),
    Case('apply response arrives late', 7, 3, (1110,), 'apply_pending', failure='expired', uncertain=True),
    Case('stop refused after accepted start', None, 7, (1010, 1020), 'rejected', policy='reference',
         failure='rejected', uncertain=True, refusal_status=7),
    Case('stop explicitly reports calibration not started', None, 7, (1010, 1020), 'stop_reported_inactive',
         policy='reference', refusal_status=0x20000508),
    Case('stop report with malformed payload', None, 7, (1010, 1020), 'start_stop_pending',
         policy='reference', failure='malformed', uncertain=True, refusal_status=0x20000508),
    Case('stop reply arrives after deadline', None, 7, (1010, 1020), 'start_stop_pending',
         policy='reference', failure='expired', uncertain=True),
    Case('no reply to startup stop', None, 7, (1010, 1020), 'start_stop_pending',
         policy='reference', failure='no-reply', uncertain=True),
)


def trial(check, case):
    with tempfile.TemporaryDirectory(prefix='srl-start-profiles-') as temporary, ExitStack() as stack:
        root = Path(temporary)
        ref, native = root / 'python', root / 'rust'
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(XDG_STATE_HOME=str(root), XDG_RUNTIME_DIR=str(root), SRANIPAL_LINUX_FRAME_DIR=str(ref),
                   SRANIPAL_LINUX_HID_NODE='frame')
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        file = LocalCalibrationProfile.for_device('serial').path
        if case.local_id is not None:
            file.parent.mkdir(parents=True)
            serial = 'other' if case.failure == 'foreign' else 'serial'
            payload = (SAVED * (case.blob_size // len(SAVED) + 1))[:case.blob_size]
            CalibrationArchive(serial, payload, case.local_id).save(file)
            if case.failure == 'checksum':
                data = json.loads(file.read_bytes())
                data['profile_id'] += 1
                file.write_text(json.dumps(data))
        command = [TRACE, '--startup-wearable', '--channel', '3', '--expected-unit-serial', 'serial',
                   '--frame-dir', native, '--startup-calibration', case.policy, '--request-timeout-ms', '100']
        if case.late_id:
            command.extend(('--calibration-dir', file.parent))
        child = stack.enter_context(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                     stderr=subprocess.PIPE, text=True))
        stack.callback(lambda: child.kill() if child.poll() is None else None)
        now = time.monotonic_ns() // 1000 - 2000
        transport = FakeTransport()
        transport.read_tracker_clock_ctrl1 = lambda deadline: now - 12_000
        clock = lambda: now / 1e6
        link = ServiceLink(transport, platform_channel=3, clock=clock, timeout=.1, backend='python')
        link.open_platform_channel(clock()+1.)
        session = EyeSession(link, response_profile='platform-service', expected_unit_serial='serial',
                             streams=(0x505,), startup_calibration=case.policy)
        service = stack.enter_context(EyeService(session, association='wearable-only', clock_method='ctrl1',
                                                sync_interval=1., clock=clock, clock_ns=lambda: now * 1000))
        service.start()
        sent = 0

        def compare_writes(row):
            nonlocal sent
            check.assertEqual(row.get('writes', []), [w.hex() for w in transport.writes[sent:]], row)
            sent = len(transport.writes)

        row = exchange(child, dict(now_us=now))
        compare_writes(row)
        apply_fragments = 0
        def receive(packet=b'', *, fail=False, advance=10, sample=False):
            nonlocal now, row, apply_fragments
            now += advance
            transport.reads.append(packet or None)
            if fail:
                with check.assertRaises((EyeSessionError, ValueError)):
                    service.step(clock()+.2)
            else:
                service.step(clock()+.2)
            record = dict(now_us=now, usb_hex=packet.hex())
            if sample:
                record['sample'] = [now, now - 12_000, now]
            row = exchange(child, record)
            if session.pending and session.pending[1] == 1110:
                apply_fragments += len(row.get('writes', []))
            compare_writes(row)
            check.assertEqual(row.get('error') is not None, fail, row)
            if not fail:
                check.assertEqual(row['pending'], list(session.pending) if session.pending else None)

        notification = b'' if case.device_id is None else inner(0x4e, 0, 3220, uint(case.device_id))
        def ack(opcode, payload=b'', *, before=b'', after=b'', fail=False, status=0, sample=False):
            identity, pending_opcode = session.pending
            check.assertEqual(pending_opcode, opcode)
            packet = envelope(8, before + inner(0x52, identity, opcode, payload, status) + after)
            receive(packet[:5])
            receive(packet[5:], fail=fail, sample=sample)

        for opcode, body in ((1000, uint(65544)), (1600, uint(0)*3), (1420, unit()), (1330, tracker_property())):
            ack(opcode, body)
        metadata_failure = case.failure in ('active', 'foreign', 'checksum')
        state = tracker_property(8, b'true' if case.failure == 'active' else b'false')
        before = b'' if case.late_id or case.coalesced_id else notification
        after = notification + inner(0x52, session.pending[0] + 1, 1110) if case.coalesced_id else b''
        ack(1490, state, before=before, after=after, fail=metadata_failure)
        if case.late_id:
            check.assertIsNone(session.pending)
            receive(envelope(8, notification))
        if case.failure == 'wait':
            check.assertIsNone(session.pending)
            receive(advance=100_001, fail=True)
        for i, opcode in enumerate(case.profile_requests):
            final_write = i == len(case.profile_requests)-1
            if final_write and case.failure == 'no-reply':
                receive(advance=100_001, fail=True)
            elif final_write and case.failure == 'expired':
                identity, pending = session.pending
                check.assertEqual(pending, opcode)
                receive(envelope(8, inner(0x52, identity, opcode)), advance=100_001, fail=True)
            else:
                malformed = final_write and case.failure == 'malformed'
                ack(opcode, b'x' if malformed else b'', status=case.refusal_status if final_write else 0,
                    fail=malformed or final_write and case.failure == 'rejected')
        expected_rejection = case.refusal_status if case.outcome in ('rejected', 'stop_reported_inactive') else None
        check.assertEqual(session.startup_calibration_rejection_status, expected_rejection)
        check.assertEqual(row['startup_calibration_rejection_status'], expected_rejection)
        check.assertEqual(session.startup_calibration_outcome, case.outcome)
        check.assertEqual(session.startup_calibration_write_pending, case.uncertain)
        check.assertEqual(row['startup_calibration_outcome'], case.outcome, row)
        check.assertEqual(row['startup_calibration_write_pending'], case.uncertain, row)
        frame = None
        if case.failure:
            check.assertTrue(row['transport_closed'] and transport.closed)
            check.assertFalse((native/'eye.frame').exists() or (ref/'eye.frame').exists())
            check.assertNotEqual(child.wait(timeout=2), 0)
        else:
            check.assertEqual(row['device_calibration_profile_id'], session.device_calibration_profile_id)
            check.assertEqual(row['startup_profile_generation'], session.startup_profile_generation)
            ack(1220, after=gaze(61, 0)[0].encode(), sample=True)
            check.assertEqual(row['sequences'], [61])
            check.assertEqual(sdk_frames(check, ref, 61), sdk_frames(check, native, 61))
            frame = 61
            now += 10
            service.stop()
            row = exchange(child, dict(now_us=now, stop=True))
            compare_writes(row)
            identity, opcode = session.pending
            check.assertEqual(opcode, 1230)
            packet = envelope(8, inner(0x52, identity, opcode))
            transport.reads.append(packet)
            service.step(clock()+.2)
            now += 10
            row = exchange(child, dict(now_us=now, usb_hex=packet.hex()))
            compare_writes(row)
            check.assertEqual(row['shutdown'], 'closed')
            child.stdin.close()
            check.assertEqual(child.wait(timeout=2), 0, child.stderr.read())
        if case.blob_size == MAX_BLOB_BYTES:
            check.assertEqual(apply_fragments, 257)
        return dict(scenario=case.name, profile_requests=list(case.profile_requests), apply_fragments=apply_fragments,
                    write_unconfirmed=case.uncertain, outcome=case.outcome, first_sdk_frame=frame,
                    usb_sha256=hashlib.sha256(b''.join(transport.writes)).hexdigest())


@unittest.skipUnless(TRACE.is_file() and LIBRARY.is_file(), 'Build the Rust eye stream and C SDK')
class StandaloneProfileTests(unittest.TestCase):
    def test_standalone_profile_startup_matches_python(self):
        for case in CASES:
            with self.subTest(scenario=case.name):
                trial(self, case)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(dict(scope='Standalone Rust wearable startup compared to the Python service on simulated USB',
                              hardware_tested=False, cases=[trial(unittest.TestCase(), case) for case in CASES]), indent=2))
    else:
        unittest.main()
