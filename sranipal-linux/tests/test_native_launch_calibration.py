import ctypes
import hashlib
import json
import sys
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch


class SimulatedCalibrationTracker:
    """USB transfers and clock for a streaming platform EyeSession."""

    def __init__(self, check, **session_options):
        from sranipal_linux.eye_service import EyeService
        from sranipal_linux.eye_session import EyeSession
        from sranipal_linux.tobii_link import ServiceLink
        from test_eye_service_integration import FakeTransport

        self.check = check
        self.now = 10.
        self.transport = FakeTransport()
        self.link = ServiceLink(self.transport, platform_channel=0, clock=lambda: self.now)
        self.link.open_platform_channel(self.now + 1)
        self.session = EyeSession(self.link, response_profile='platform-service', streams=(0x505,),
                                  allow_partial_measurements=True, **session_options)
        self.service = EyeService(self.session, clock_method='ctrl1', association='wearable-only', sync_interval=5,
                                  clock=lambda: self.now, clock_ns=lambda: round(self.now * 1e9))

    def start_metadata(self):
        from test_eye_session import tracker_property, uint, unit
        self.service.start()
        for opcode, body in ((1000, uint(65544)), (1600, uint(0) * 3), (1420, unit()),
                             (1330, tracker_property())):
            self.respond(opcode, body)

    def start(self):
        from test_eye_session import tracker_property
        self.start_metadata()
        self.respond(1490, tracker_property(3, b'false'))
        self.respond(1220)
        self.check.assertEqual(self.session.state.value, 'streaming')

    def step(self):
        return self.service.step(self.now + 1)

    def respond(self, opcode, payload=b'', status=0):
        from sranipal_linux.tobii_protocol import decode_service_message
        from test_eye_service_integration import envelope, inner
        request = decode_service_message(self.transport.writes[-1][8:], backend='python')
        self.check.assertEqual(request.opcode, opcode)
        wire = envelope(inner(0x52, request.message_id, opcode, payload, status))
        self.transport.reads.extend((wire[:5], wire[5:]))
        self.step()
        self.step()

    def stop(self):
        self.service.stop()
        self.respond(1230)
        self.check.assertEqual(self.link.broker.pending_count, 0)
        self.check.assertTrue(self.transport.closed)


@contextmanager
def watch_calibration(backend):
    # Require the real service to call the Rust transaction owner for each response.
    accepted = []
    status_mapper = None
    with ExitStack() as stack:
        if backend == 'rust':
            from sranipal_linux import rust_calibration
            from sranipal_linux.rust_calibration import RustCalibrationTransaction
            accept = RustCalibrationTransaction.accept

            def observe(self, reply, now):
                accepted.append((reply.message_id, reply.opcode, reply.status))
                return accept(self, reply, now)

            stack.enter_context(patch.object(RustCalibrationTransaction, 'accept', observe))
            status_mapper = stack.enter_context(patch.object(
                rust_calibration, 'htc_error_from_calibration_response', wraps=rust_calibration.htc_error_from_calibration_response))
        yield accepted, status_mapper


@unittest.skipUnless(os.getenv("SRANIPAL_TEST_LIBRARY"), "Native library required")
class CalibrationLaunchTests(unittest.TestCase):
    def test_launch_waits_returns_exit_code_and_excludes_second_caller(self):
        launch = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"]).LaunchEyeCalibration
        launch.argtypes = [ctypes.c_void_p]
        launch.restype = ctypes.c_int32
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / "calibration helper"
            program.write_text("#!/bin/sh\ntouch \"$XDG_RUNTIME_DIR/started\"\n"
                               "while [ ! -f \"$XDG_RUNTIME_DIR/finished\" ]; do sleep .02; done\nexit 7\n")
            program.chmod(0o700)
            with patch.dict(os.environ, XDG_RUNTIME_DIR=directory, SRANIPAL_LINUX_EYE_ENABLED="1",
                            SRANIPAL_LINUX_CALIBRATION_PROGRAM=str(program)), ThreadPoolExecutor(1) as pool:
                first = pool.submit(launch, None)
                try:
                    deadline = time.monotonic() + 2
                    while not (root / "started").exists() and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertTrue((root / "started").exists())
                    self.assertFalse(first.done())
                    self.assertEqual(launch(None), 2001)
                finally:
                    (root / "finished").touch()
                self.assertEqual(first.result(2), 7)
                program.unlink()
                self.assertEqual(launch(None), 1031)
                with patch.dict(os.environ, SRANIPAL_LINUX_EYE_ENABLED="0"):
                    self.assertEqual(launch(None), 1034)

    def test_bundled_presenter_requires_matching_result_for_success(self):
        import sys
        launch = ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY']).LaunchEyeCalibration
        launch.argtypes = [ctypes.c_void_p]
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, XDG_RUNTIME_DIR=directory, SRANIPAL_LINUX_EYE_ENABLED='1',
                PATH=directory + os.pathsep + os.environ['PATH']):
            os.environ.pop('SRANIPAL_LINUX_CALIBRATION_PROGRAM', None)
            program = Path(directory) / 'sranipal-linux-calibrate-vr'
            for payload in (b'', b'\0', (1026).to_bytes(4, 'little')):
                with self.subTest(payload=payload):
                    program.write_text(f'#!{sys.executable}\nimport os, sys\n'
                                       f'os.pwrite(int(sys.argv[2].split("=")[1]), {payload!r}, 0)\n')
                    program.chmod(0o700)
                    self.assertEqual(launch(None), 1)

    def test_child_presenter_collects_five_targets_from_shared_service(self):
        self.compare_backends()

    def test_sdk_relative_presenters_complete_normal_calibration_without_path(self):
        for layout, bin_dir in (('lib', 'bin'), ('build/native', '.venv/bin')):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as directory:
                prefix = Path(directory) / 'relocated SDK'
                library = prefix / layout / 'libSRanipal.so'
                library.parent.mkdir(parents=True)
                shutil.copyfile(os.environ['SRANIPAL_TEST_LIBRARY'], library)
                presenter_dir = prefix / bin_dir
                presenter_dir.mkdir(parents=True)
                self.write_presenter(presenter_dir)
                if layout == 'build/native':
                    relative = Path('src/sranipal_linux/calibration_vr_client.py')
                    (prefix / relative).parent.mkdir(parents=True)
                    shutil.copyfile(Path(__file__).resolve().parents[1] / relative, prefix / relative)
                # Run the existing fit, cancellation, five-point, signed-result
                # and emitted wire checks through the relocated shared object.
                search = prefix / 'unusable PATH entry'
                if layout == 'build/native':
                    search.touch()
                self.run_tracker(directory, 'python', library=library, search_path=str(search))

    def test_missing_explicit_and_broken_path_launchers_do_not_select_a_neighbor(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, XDG_RUNTIME_DIR=directory, SRANIPAL_LINUX_EYE_ENABLED='1'):
            os.environ.pop('SRANIPAL_LINUX_CALIBRATION_PROGRAM', None)
            root = Path(directory)
            library = root / 'lib/libSRanipal.so'
            library.parent.mkdir()
            shutil.copyfile(os.environ['SRANIPAL_TEST_LIBRARY'], library)
            launch = ctypes.CDLL(str(library)).LaunchEyeCalibration
            search = root / 'search'
            search.mkdir()
            os.environ['PATH'] = str(search)
            self.assertEqual(launch(None), 1031)
            (root / 'bin').mkdir()
            neighbor = root / 'bin/sranipal-linux-calibrate-vr'
            neighbor.write_text('#!/bin/sh\nexit 9\n')
            neighbor.chmod(0o700)
            with patch.dict(os.environ, SRANIPAL_LINUX_CALIBRATION_PROGRAM=str(root / 'missing')):
                self.assertEqual(launch(None), 1031)
            selected = search / neighbor.name
            for shebang, mode, result in (('#!/bin/sh', 0o700, 7), ('#!/missing/interpreter', 0o700, 1031),
                                          ('#!/bin/sh', 0o600, 1031)):
                selected.write_text(f'{shebang}\nexit 7\n')
                selected.chmod(mode)
                self.assertEqual(launch(None), result)
            # A lookalike build directory without the project source marker
            # must not launch anything from a neighboring virtual environment.
            selected.unlink()
            lookalike = root / 'build/native/libSRanipal.so'
            lookalike.parent.mkdir(parents=True)
            shutil.copyfile(library, lookalike)
            virtual = root / '.venv/bin' / neighbor.name
            virtual.parent.mkdir(parents=True)
            shutil.copy(neighbor, virtual)
            self.assertEqual(ctypes.CDLL(str(lookalike)).LaunchEyeCalibration(None), 1031)

    def compare_backends(self):
        from sranipal_linux.rust_library import default_library
        with tempfile.TemporaryDirectory() as directory:
            self.write_presenter(directory)
            reference = self.run_tracker(directory, 'python')
        if default_library().is_file():
            with tempfile.TemporaryDirectory() as directory:
                self.write_presenter(directory)
                self.assertEqual(self.run_tracker(directory, 'rust'), reference)
        trials, _ = reference
        return trials

    @staticmethod
    def write_presenter(directory, *, use_producer_frames=False):
        program = Path(directory) / "sranipal-linux-calibrate-vr"
        # Use the real SDK launch arguments and calibration client; simulate
        # the OpenVR display and its animation clock.
        program.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
                           f"use_producer_frames = {use_producer_frames!r}\n" + """
from unittest.mock import patch
from test_openvr_calibration_presenter import FakeOpenVR
from sranipal_linux import calibration_vr_client as vr
from sranipal_linux.frames import EyeDataV2, publish
import os
cancel_fit = os.environ.get('TEST_CANCEL_FIT') == '1'
os.environ['SRANIPAL_LINUX_CALIBRATION_BACKEND'] = 'openvr'
assert len(sys.argv) == 3 and sys.argv[1] == '--from-sdk' and sys.argv[2].startswith('--sdk-result-fd=')
sys.stdin.close()
os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
display = FakeOpenVR()
now = [0.]
sample = EyeDataV2()
for eye in (sample.verbose.left, sample.verbose.right):
    eye.validity = 17
    eye.pupil_position.x = eye.pupil_position.y = .5
last_sample = -1.
def tick(dt):
    global last_sample
    now[0] += dt
    if cancel_fit and now[0] > .25:
        display.dashboard_open = True
    if use_producer_frames and now[0] > 30:
        raise TimeoutError('Presenter did not complete using the native eye frames')
    if not use_producer_frames and now[0] - last_sample >= .1:
        sample.frame_sequence += 1
        publish(sample)
        last_sample = now[0]
actual_presenter = vr.OpenVRCalibrationPresenter
def presenter(*args, **kwargs):
    return actual_presenter(*args, **kwargs, library=display, clock=lambda: now[0], sleep=tick)
with patch.object(vr, 'OpenVRCalibrationPresenter', presenter):
    status = vr.main()
if cancel_fit:
    assert status == 2002 % 256
    assert display.calls[-1] == ('shutdown',)
    sys.exit(status)
assert sum(event[0] == 'show' for event in display.calls) >= 7
from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS, WINDOWS_FOCUS_DIAMETER
assert ('width', 123, WINDOWS_FOCUS_DIAMETER) in display.calls
positions = [tuple(row[3] for row in event[3]) for event in display.calls if event[0] == 'transform']
assert all((x,y,-z) in positions for x,y,z in WINDOWS_FIVE_TARGETS)
assert len(positions) > 100
assert 24.49 < now[0] < 24.7
assert display.calls[-1] == ('shutdown',)
sys.exit(status)
""")
        program.chmod(0o700)

    def run_tracker(self, directory, backend, *, library=None, search_path=None):
        from sranipal_linux.calibration_client import CalibrationClient
        from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
        from sranipal_linux.openvr_ipd import DEFAULT_IPD_METERS
        from sranipal_linux.tobii_commands import (calibration_point, calibration_point_from_htc,
                                                   lens_configuration, lens_vectors_from_ipd)
        from sranipal_linux.tobii_protocol import decode_service_message

        launch = ctypes.CDLL(str(library or os.environ['SRANIPAL_TEST_LIBRARY'])).LaunchEyeCalibration
        launch.argtypes = [ctypes.c_void_p]
        launch.restype = ctypes.c_int32
        reports = []
        with patch.dict(os.environ, XDG_RUNTIME_DIR=directory, XDG_STATE_HOME=directory,
                        SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_WIRE=backend,
                        SRANIPAL_LINUX_EYE_ENABLED='1',
                        PATH=search_path if search_path is not None else directory + os.pathsep + os.environ['PATH']):
            os.environ.pop('SRANIPAL_LINUX_CALIBRATION_PROGRAM', None)
            os.environ.pop('SRANIPAL_LINUX_CALIBRATION_ARGS', None)
            tracker = SimulatedCalibrationTracker(self)
            service, session, transport = tracker.service, tracker.session, tracker.transport
            with service, ThreadPoolExecutor(1) as pool, watch_calibration(backend) as (accepted, status_mapper):
                tracker.start()
                service.enable_calibration_api(directory=directory)
                before = len(transport.writes)
                with patch.dict(os.environ, TEST_CANCEL_FIT='1'):
                    self.assertEqual(launch(None), 2002)
                self.assertEqual(len(transport.writes), before)
                self.assertFalse((Path(directory) / 'calibration-handles.sqlite3').exists())

                from sranipal_linux.calibration_log import dashboard_calibration
                history = Path(directory) / 'sranipal-linux/calibration-history.ini'
                for operation, rejected_index, raw, expected, succeeds in (
                        ('collect', 0, 0x20000508, 0, False), ('collect', 4, 0x20000508, 1026, False),
                        ('compute', 0, 0x20000508, 1026, False), ('compute', 0, 0x20000502, -2, False),
                        ('compute', 0, 0, 0, True)):
                    before = len(transport.writes)
                    future = pool.submit(dashboard_calibration, lambda: launch(None))
                    deadline = time.monotonic() + 8
                    operations = []
                    expected_replies = []
                    while not future.done() and time.monotonic() < deadline:
                        tracker.step()
                        pending = session.calibration.pending
                        if pending is not None:
                            index = operations.count(operation)
                            operations.append(pending.operation)
                            status = raw if pending.operation == operation and index == rejected_index else 0
                            expected_replies.append((pending.command.message_id, pending.command.opcode, status))
                            tracker.respond(pending.command.opcode, status=status)
                        time.sleep(.005)
                    self.assertEqual(future.result(timeout=2), (expected, succeeds))
                    self.assertEqual(history.exists(), succeeds)
                    writes = transport.writes[before:]
                    messages = [decode_service_message(wire[8:], backend='python') for wire in writes]
                    self.assertEqual([m.opcode for m in messages], [1470, 1010, 1060] + [1031] * 5 +
                                     ([1070] if operation == 'compute' else []) + [1020])
                    self.assertEqual([m.message_id for m in messages], list(range(before + 1, before + 1 + len(writes))))
                    vectors = lens_vectors_from_ipd(DEFAULT_IPD_METERS, backend='python')
                    self.assertEqual(messages[0].payload, lens_configuration(1, *vectors, backend='python').payload)
                    for message, target in zip(messages[3:8], WINDOWS_FIVE_TARGETS, strict=True):
                        point = calibration_point_from_htc(target, backend='python')
                        self.assertEqual(message.payload, calibration_point(1, point, backend='python').payload)
                    self.assertEqual(session.calibration.state.value, 'idle')
                    self.assertEqual(tracker.link.broker.pending_count, 0)
                    if backend == 'rust':
                        self.assertEqual(accepted, expected_replies)
                        accepted.clear()
                        # An acknowledged stop resolves through local profile policy.
                        self.assertEqual([call.args for call in status_mapper.call_args_list],
                                         [(op, status) for _, op, status in expected_replies if op != 1020])
                        status_mapper.reset_mock()
                    reports.append(dict(operation=operation, index=rejected_index, device_status=raw,
                                        sdk_result=expected, saved_history=succeeds, requests=[m.opcode for m in messages],
                                        wire_sha256=hashlib.sha256(b''.join(writes)).hexdigest()))

                client = CalibrationClient(directory=directory)
                handle = client.initial()
                client.release(handle)
                tracker.stop()
        return reports, tuple(transport.writes)

    def test_calibration_read_recovery_and_lost_write_keep_sdk_gaze_available(self):
        from sranipal_linux.rust_library import default_library
        reference = self.recovery('python')
        if default_library().is_file():
            self.assertEqual(self.recovery('rust'), reference)

    def recovery(self, backend):
        from sranipal_linux.calibration import CalibrationError
        from sranipal_linux.frames import EyeData, EyeDataV2
        from sranipal_linux.tobii_protocol import decode_service_message
        from test_eye_service_integration import envelope, event_wearable, inner
        from test_eye_session import blob, tracker_property, uint

        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=directory, XDG_RUNTIME_DIR=directory,
                                           SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_WIRE=backend,
                                           SRANIPAL_LINUX_EYE_ENABLED='1', SRANIPAL_LINUX_HID_NODE='frame'))
            tracker = SimulatedCalibrationTracker(self)
            stack.enter_context(tracker.service)
            tracker.start()
            accepted, _ = stack.enter_context(watch_calibration(backend))
            session = tracker.session
            transaction = session.calibration
            session.calibrate('start')
            tracker.respond(1010)
            session.calibrate('collect', (.25, .75), eyes=1)
            tracker.respond(1032, uint(2))
            self.assertEqual(transaction.last_result.platform_per_eye_result, 2)
            session.calibrate('compute', per_eye_results=True)
            tracker.respond(1071, uint(19))
            self.assertEqual((transaction.last_result.per_eye_result, transaction.last_result.platform_per_eye_result),
                             (19, 3))
            session.calibrate('discard', (.25, .75), eyes=1)
            tracker.respond(1080)

            malformed = session.calibrate('retrieve_changed_profile')
            tracker.respond(1100, b'bad profile')
            with self.assertRaisesRegex(CalibrationError, 'Unusable calibration profile'):
                transaction.reply_for(malformed.message_id, malformed.opcode)
            self.assertEqual(transaction.state.value, 'active')
            self.assertIsNone(transaction.last_result)
            expired = session.calibrate('retrieve_changed_profile')
            tracker.now = transaction.pending.deadline
            tracker.step()
            with self.assertRaisesRegex(CalibrationError, 'timed out'):
                transaction.reply_for(expired.message_id, expired.opcode)
            self.assertEqual(transaction.state.value, 'active')

            current = session.calibrate('retrieve_changed_profile')
            tracker.transport.reads.append(envelope(inner(0x52, expired.message_id, 1100, blob(b'old'))))
            tracker.step()
            self.assertIsNone(transaction.reply_for(current.message_id, 1100))
            tracker.respond(1100, blob(b'profile from current request'))
            self.assertEqual(transaction.last_result.blob, b'profile from current request')
            refused = session.calibrate('stop')
            tracker.respond(1020, b'device detail', status=7)
            self.assertEqual(transaction.state.value, 'active')
            self.assertEqual(transaction.reply_for(refused.message_id, 1020).payload, b'device detail')
            self.assertEqual(transaction.last_result.status, 7)

            lost = session.calibrate('clear')
            count = len(tracker.transport.writes)
            tracker.now = transaction.pending.deadline
            # A gaze measurement arrives in the same transfer as the late write ack.
            packet = inner(0x52, lost.message_id, lost.opcode) + inner(0x53, 0, 0x505, event_wearable(71))
            tracker.transport.reads.append(envelope(packet))
            frame, = tracker.step()
            self.assertEqual(frame.frame_sequence, 71)
            self.assertEqual(transaction.state.value, 'uncertain')
            with self.assertRaises(CalibrationError):
                session.calibrate('clear')
            self.assertEqual(len(tracker.transport.writes), count)

            sdk = ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
            sdk_frames = []
            for kind, getter, data in ((0, sdk.GetEyeData, EyeData()), (2, sdk.GetEyeData_v2, EyeDataV2())):
                self.assertEqual(sdk.Initial(kind, None), 0)
                stack.callback(sdk.Release, kind)
                self.assertEqual(getter(ctypes.byref(data)), 0)
                self.assertEqual(data.frame_sequence, 71)
                sdk_frames.append(hashlib.sha256(bytes(data)).hexdigest())
            session.query_tracker_state()
            tracker.respond(1490, tracker_property(8, b'true'))
            self.assertEqual(transaction.state.value, 'uncertain')
            tracker.service.reconcile_console_calibration(
                device_calibration_active=session.tracker_state_result.calibration_active)
            self.assertEqual(transaction.state.value, 'active')
            session.calibrate('stop')
            tracker.respond(1020)
            session.calibrate('apply', b'synthetic profile')
            tracker.respond(1110)
            session.calibrate('retrieve')
            tracker.respond(1100, blob(b''))
            self.assertEqual(transaction.last_result.blob, b'')
            self.assertEqual(transaction.state.value, 'idle')
            tracker.stop()
            opcodes = [decode_service_message(wire[8:], backend='python').opcode for wire in tracker.transport.writes]
            if backend == 'rust':
                self.assertEqual([op for _, op, _ in accepted],
                                 [1010, 1032, 1071, 1080, 1100, 1100, 1020, 1020, 1110, 1100])
            return dict(requests=opcodes, wire_sha256=hashlib.sha256(b''.join(tracker.transport.writes)).hexdigest(),
                        sdk_sequence_during_write_timeout=71, sdk_sha256=sdk_frames,
                        full_per_eye_compute_result=19, platform_per_eye_compute_result=3,
                        lost_write_retransmissions=opcodes.count(1060) - 1)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        from sranipal_linux.rust_library import default_library
        if not default_library().is_file():
            raise SystemExit('Build the Rust library for the calibration comparison')
        check = CalibrationLaunchTests()
        profiles = check.recovery('python')
        check.assertEqual(check.recovery('rust'), profiles)
        print(json.dumps(dict(scope='Compiled SDK launch, five-target presenter and simulated platform USB.',
                              hardware_tested=False, cancelled_sdk_result=2002, cancelled_calibration_writes=0,
                              launches=check.compare_backends(), recovery=profiles), indent=2))
    else:
        unittest.main()
