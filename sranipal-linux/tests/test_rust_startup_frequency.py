"""Compare saved gaze-rate startup on simulated USB through both public eye SDK getters."""
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from sranipal_linux.advanced_frequency import save_frequency
from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.eye_service import EyeService
from sranipal_linux.eye_session import EyeSession, EyeSessionError
from sranipal_linux.local_calibration_profile import LocalCalibrationProfile, tracker_state_path
from sranipal_linux.tobii_link import ServiceLink
from sranipal_linux.tobii_protocol import decode_service_message
from test_advanced_frequency import pairs
from test_eye_service_integration import FakeTransport, inner
from test_eye_session import tracker_property, uint, unit
from test_rust_eye_stream import EXE, envelope, exchange, gaze
from test_rust_wearable_startup import LIBRARY, sdk_frames

TRACE = Path(os.environ.get('SRANIPAL_TEST_EYE_STREAM', EXE))
REFERENCE = 'c2c00f04cee1df06511260437ef732302f6b713e'


@dataclass(frozen=True)
class Reply:
    opcode: int
    body: bytes = b''
    status: int = 0
    late: bool = False
    premature_opcode: int | None = None


CAPABLE = Reply(1670, pairs((1, 90), (2, 120)))
SELECT = Reply(1670, pairs((7, 120), (9, 90), (10, 90)))
SET = Reply(1660)


@dataclass(frozen=True)
class Case:
    name: str
    outcome: str
    replies: tuple = ()
    saved: int | bytes | None = 90
    selected_mode: int | None = None
    unconfirmed: bool = False
    enabled: bool = True
    restore_calibration: bool = False
    explicit_directory: bool = False
    refuse_calibration: bool = False


CASES = (
    Case('disabled with a saved rate', 'disabled', enabled=False),
    Case('only another serial has a saved rate', 'no_saved_rate', saved=None),
    Case('three-byte setting', 'invalid_saved_setting', saved=b'abc'),
    Case('five-byte setting', 'invalid_saved_setting', saved=b'abcde'),
    Case('zero advertised modes', 'unavailable', (Reply(1670, pairs()),)),
    Case('single advertised mode', 'unavailable', (Reply(1670, pairs((2, 90))),)),
    Case('capability query refused', 'unavailable', (Reply(1670, status=7),)),
    Case('unparseable capability list', 'invalid_advertisement', (Reply(1670, b'x'),)),
    Case('capability response fragmented across expiry', 'query_timed_out',
         (Reply(1670, CAPABLE.body, late=True),)),
    Case('second query refused', 'unavailable', (CAPABLE, Reply(1670, status=7))),
    Case('malformed second list', 'invalid_advertisement', (CAPABLE, Reply(1670, SELECT.body[:-1]))),
    Case('second query timed out', 'query_timed_out', (CAPABLE, Reply(1670, SELECT.body, late=True))),
    Case('rate disappears on second query', 'rate_unavailable', (CAPABLE, Reply(1670, pairs((3, 60))))),
    Case('first matching mode is zero', 'rate_unavailable', (CAPABLE, Reply(1670, pairs((0, 90), (8, 90))))),
    Case('first matching mode from the second list', 'applied', (CAPABLE, SELECT, SET), selected_mode=9),
    Case('calibration apply before frequency restore', 'applied', (CAPABLE, SELECT, SET), selected_mode=9,
         restore_calibration=True, explicit_directory=True),
    Case('calibration refusal still restores frequency', 'applied', (CAPABLE, SELECT, SET), selected_mode=9,
         restore_calibration=True, refuse_calibration=True),
    Case('premature query and set replies in preceding reads', 'applied',
         (Reply(1670, CAPABLE.body, premature_opcode=1670), Reply(1670, SELECT.body, premature_opcode=1660), SET),
         selected_mode=9),
    Case('all u32 bits survive setting and mode', 'applied',
         (CAPABLE, Reply(1670, pairs((0xffffffff, 0xffffffff))), SET), saved=0xffffffff, selected_mode=0xffffffff),
    Case('zero Hz with a selectable mode', 'applied',
         (CAPABLE, Reply(1670, pairs((3, 0))), SET), saved=0, selected_mode=3),
    Case('last of 4094 advertised modes', 'applied',
         (CAPABLE, Reply(1670, pairs(*(((3, 120),) * 4093), (4, 90))), SET), selected_mode=4),
    Case('set refused by tracker', 'rejected', (CAPABLE, SELECT, Reply(1660, status=7)), selected_mode=9),
    Case('set returned unexpected acknowledgement data', 'uncertain',
         (CAPABLE, SELECT, Reply(1660, b'x')), selected_mode=9, unconfirmed=True),
    Case('set acknowledgement fragmented across expiry', 'uncertain',
         (CAPABLE, SELECT, Reply(1660, late=True, premature_opcode=1220)), selected_mode=9, unconfirmed=True),
)


def trial(check, case):
    with tempfile.TemporaryDirectory(prefix='srl-gaze-rate-') as tmp, ExitStack() as stack:
        root = Path(tmp)
        ref, native = root / 'python', root / 'rust'
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(XDG_STATE_HOME=tmp, XDG_RUNTIME_DIR=tmp, SRANIPAL_LINUX_FRAME_DIR=str(ref),
                   SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_WIRE='python')
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        save_frequency('another serial', 60)
        setting = tracker_state_path('serial', 'frequency', '.bin')
        if isinstance(case.saved, int):
            save_frequency('serial', case.saved)
        elif case.saved is not None:
            setting.write_bytes(case.saved)
        command = [TRACE, '--startup-wearable', '--channel', '3', '--frame-dir', native,
                   '--expected-unit-serial', 'serial', '--request-timeout-ms', '100']
        if case.enabled:
            command.append('--restore-frequency')
        if case.explicit_directory:
            # Native sees the setting only in the explicitly supplied directory.
            override = root / 'imported frequency'
            override.mkdir()
            (override / setting.name).write_bytes(setting.read_bytes())
            command.extend(('--frequency-dir', override))
        policy = 'saved-profile' if case.restore_calibration else 'off'
        if case.restore_calibration:
            path = LocalCalibrationProfile.for_device('serial').path
            path.parent.mkdir(parents=True)
            CalibrationArchive('serial', b'saved calibration', 7).save(path)
            command.extend(('--startup-calibration', policy))
        native_env = env.copy()
        if case.explicit_directory:
            native_env['XDG_STATE_HOME'] = str(root / 'empty state')
            if case.restore_calibration:
                command.extend(('--calibration-dir', path.parent))
        child = stack.enter_context(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                     stderr=subprocess.PIPE, text=True, env=native_env))
        stack.callback(lambda: child.kill() if child.poll() is None else None)
        # The simulated timeout advances time without sleeping. Keep published SDK data in the recent past.
        now = time.monotonic_ns() // 1000 - 10_000 - (100_001 if any(r.late for r in case.replies) else 0)
        clock = lambda: now / 1e6
        usb = FakeTransport()
        usb.read_tracker_clock_ctrl1 = lambda deadline: now - 12_000
        link = ServiceLink(usb, platform_channel=3, backend='python', clock=clock, timeout=.1)
        link.open_platform_channel(clock() + 1)
        session = EyeSession(link, response_profile='platform-service', streams=(0x505,),
                             expected_unit_serial='serial', startup_calibration=policy,
                             persist_advanced_frequency=case.enabled)
        service = stack.enter_context(EyeService(session, association='wearable-only', clock_method='ctrl1',
                                                sync_interval=1., clock=clock, clock_ns=lambda: now * 1000))
        service.start()
        sent = 0

        def compare(failed=False, **inputs):
            nonlocal sent
            row = exchange(child, dict(now_us=now, **inputs))
            check.assertEqual(row.get('error') is not None, failed, row)
            check.assertEqual(row['writes'], [buf.hex() for buf in usb.writes[sent:]], row)
            sent = len(usb.writes)
            if 'startup_frequency' in row:
                check.assertEqual(row['startup_frequency']['outcome'], session.startup_frequency_outcome)
                check.assertEqual(row['startup_frequency']['write_unconfirmed'], session.frequency_write_unconfirmed)
                if not failed:
                    check.assertEqual(row['pending'], list(session.pending) if session.pending else None)
            return row

        row = compare()

        def receive(chunk, delay=10, with_gaze=False, fail=False):
            nonlocal now, row
            now += delay
            usb.reads.append(chunk)
            if fail:
                with check.assertRaises(EyeSessionError):
                    service.step(clock() + .2)
            else:
                service.step(clock() + .2)
            extra = {'sample': [now, now - 12_000, now]} if with_gaze else {}
            row = compare(failed=fail, usb_hex=chunk.hex(), **extra)

        def reply(r, *, before=b'', after=b'', with_gaze=False, fail=False):
            identity, op = session.pending
            check.assertEqual(op, r.opcode)
            premature = inner(0x52, identity+1, r.premature_opcode, status=7) if r.premature_opcode else b''
            packet = envelope(8, before + inner(0x52, identity, op, r.body, r.status) + premature + after)
            receive(packet[:13])
            for i in range(13, len(packet), 8192):
                last = i + 8192 >= len(packet)
                receive(packet[i:i+8192], delay=100_001 if last and r.late else 10,
                        with_gaze=last and with_gaze, fail=last and fail)

        for op, body in ((1000, uint(65544)), (1600, uint(0)*3), (1420, unit()), (1330, tracker_property())):
            reply(Reply(op, body))
        profile_id = inner(0x4e, 0, 3220, uint(3)) if case.restore_calibration else b''
        reply(Reply(1490, tracker_property(8, b'false')), before=profile_id)
        if case.restore_calibration:
            reply(Reply(1110, status=7 if case.refuse_calibration else 0))
            check.assertEqual(row['startup_calibration_rejection_status'], 7 if case.refuse_calibration else None)
            check.assertEqual(row['startup_calibration_outcome'], 'rejected' if case.refuse_calibration else 'applied')
        for r in case.replies:
            reply(r)
        status = row['startup_frequency']
        check.assertEqual(status['outcome'], case.outcome)
        check.assertEqual(status['write_unconfirmed'], case.unconfirmed)
        check.assertEqual(status['selected_mode'], case.selected_mode)
        expected_hz = case.saved if case.enabled and isinstance(case.saved, int) else None
        check.assertEqual(status['saved_hz'], expected_hz)
        check.assertEqual(session.pending[1], 1220)
        reply(Reply(1220), after=gaze(73, 0)[0].encode(), with_gaze=True)
        check.assertEqual(row['sequences'], [73])
        check.assertEqual(sdk_frames(check, native, 73), sdk_frames(check, ref, 73))
        now += 10
        service.stop()
        compare(stop=True)
        identity, opcode = session.pending
        check.assertEqual(opcode, 1230)
        receive(envelope(8, inner(0x52, identity, opcode)))
        check.assertEqual(row['shutdown'], 'closed')
        child.stdin.close()
        check.assertEqual(child.wait(timeout=3), 0)

        requests = [decode_service_message(raw[8:], backend='python') for raw in usb.writes]
        order = [r.opcode for r in requests]
        expected_order = [1000, 1600, 1420, 1330, 1490] + ([1110] if case.restore_calibration else [])
        ending = [1220, 1230]
        check.assertEqual(order, expected_order + [r.opcode for r in case.replies] + ending)
        set_requests = [r.payload for r in requests if r.opcode == 1660]
        if case.selected_mode is not None:
            check.assertEqual(set_requests, [pairs((case.selected_mode, case.saved))[18:]])
        else:
            check.assertFalse(set_requests)
        original_setting = struct.pack('<I', case.saved) if isinstance(case.saved, int) else case.saved
        check.assertEqual(setting.read_bytes() if setting.exists() else None, original_setting)
        return dict(scenario=case.name, startup_opcodes=order, saved_hz=expected_hz, selected_mode=case.selected_mode,
                    outcome=case.outcome, write_unconfirmed=case.unconfirmed, first_sdk_frame=73,
                    usb_sha256=hashlib.sha256(b''.join(usb.writes)).hexdigest())


@unittest.skipUnless(TRACE.is_file() and LIBRARY.is_file(), 'Build the Rust eye stream and C SDK')
class StartupFrequencyTests(unittest.TestCase):
    def test_standalone_frequency_restore_matches_python(self):
        for case in CASES:
            with self.subTest(scenario=case.name):
                trial(self, case)


def report(cases=CASES):
    return dict(scope='Python and standalone Rust simulated eye startup with both C SDK getters',
                hardware_tested=False, cases=[trial(unittest.TestCase(), case) for case in cases])


def verify_reference():
    current = report()
    script = Path(__file__).resolve()
    with tempfile.TemporaryDirectory(prefix='srl-rate-reference-') as tmp:
        archive = Path(tmp) / 'reference.zip'
        subprocess.run(['git', 'archive', '--format=zip', f'--output={archive}', REFERENCE,
                        '--', ':(glob)src/sranipal_linux/*.py'], cwd=script.parents[1], check=True)
        source = str(archive / 'src')
        env = os.environ.copy()
        env['PYTHONPATH'] = os.pathsep.join([source, env.get('PYTHONPATH', '')])
        previous = subprocess.check_output([sys.executable, script, '--reference-cases', source], env=env)
    # This frozen Python revision aborted tracking after a refused calibration restore.
    # Keep comparing every unaffected scenario; the refusal now follows the Windows service.
    historical = [result for case, result in zip(CASES, current['cases'], strict=True) if not case.refuse_calibration]
    unittest.TestCase().assertEqual({**current, 'cases':historical}, json.loads(previous))
    current['verification'] = dict(python_reference_revision=REFERENCE,
                                   matching_reference_scenarios=len(historical),
                                   calibration_refusal_reference='calibration-startup-sync.json',
                                   matching_reference_report_sha256=hashlib.sha256(previous).hexdigest(),
                                   standalone_binary_sha256=hashlib.sha256(TRACE.read_bytes()).hexdigest(),
                                   sdk_library_sha256=hashlib.sha256(LIBRARY.read_bytes()).hexdigest())
    return current


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(verify_reference(), indent=2))
    elif len(sys.argv) == 3 and sys.argv[1] == '--reference-cases':
        import sranipal_linux.eye_session
        if Path(sranipal_linux.eye_session.__file__).parents[1] != Path(sys.argv[2]):
            raise RuntimeError('Expected the eye service imported from the frozen reference')
        print(json.dumps(report(case for case in CASES if not case.refuse_calibration), indent=2))
    else:
        unittest.main()
