"""Synthetic Tobii USB profile notifications, startup and SDK calibration lifecycle."""
import os
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.calibration import CalibrationState
from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.eye_service import EyeService
from sranipal_linux.eye_session import EyeSession, EyeSessionError, SessionState
from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
from sranipal_linux.rust_library import default_library
from sranipal_linux.tobii_link import ServiceLink
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import FakeTransport, envelope, inner, event_wearable
from test_eye_session import blob, uint, unit, tracker_property


class ProfileLifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = temp.name
        env = patch.dict(os.environ, XDG_STATE_HOME=root, SRANIPAL_LINUX_FRAME_DIR=root)
        env.start()
        self.addCleanup(env.stop)
        self.root = root
        self.local = LocalCalibrationProfile.for_device('serial')
        self.local.path.parent.mkdir(parents=True)
        self.now = 10.

    def connect(self, policy='saved-profile', **options):
        self.transport = FakeTransport()
        self.link = ServiceLink(self.transport, platform_channel=0, clock=lambda:self.now)
        self.link.open_platform_channel(20)
        self.session = EyeSession(self.link, response_profile='platform-service', streams=(0x505,),
                                  startup_calibration=policy, **options)
        self.frames = []
        self.service = EyeService(self.session, clock_method='ctrl1', sync_interval=2,
                                  publisher=self.frames.append, clock=lambda:self.now, clock_ns=lambda:10_000_000_000)
        self.addCleanup(self.service.close)
        self.service.start()
        self.reply(1000,uint(65544))
        self.reply(1600,uint(0)+uint(0)+uint(0))
        self.reply(1420,unit())
        self.reply(1330,tracker_property())

    def last_command(self):
        return decode_service_message(self.transport.writes[-1][8:])

    def deliver(self, packets):
        self.transport.reads.append(envelope(packets))
        return self.service.step(self.now+1)

    def reply(self, opcode, payload=b'', status=0):
        command = self.last_command()
        self.assertEqual(command.opcode,opcode)
        return self.deliver(inner(0x52,command.message_id,opcode,payload,status))

    def notify(self, profile_id):
        return self.deliver(inner(0x4e,51,3220,uint(profile_id)))

    def start_stream(self):
        self.reply(1220)
        self.assertEqual(self.session.state,SessionState.STREAMING)

    def archive(self, profile_id, data=b'old'):
        CalibrationArchive('serial', data, profile_id).save(self.local.path,replace=True)

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust library to compare startup backends')
    def test_metadata_handoff_to_saved_profile_and_frequency_matches_on_both_backends(self):
        from sranipal_linux.advanced_frequency import save_frequency
        from test_advanced_frequency import pairs
        from test_stream_catalog import catalog

        self.archive(12, b'synthetic-profile')
        save_frequency('serial', 90)
        for already_calibrating in (False, True):
            writes = []
            for backend in ('python', 'rust'):
                with self.subTest(backend=backend, active=already_calibrating), patch.dict(
                        os.environ, SRANIPAL_LINUX_WIRE=backend):
                    self.connect(discover_stream_types=True, persist_advanced_frequency=True)
                    self.notify(9)
                    state = b'true' if already_calibrating else b'false'
                    self.reply(1490, tracker_property(8, state))
                    self.assertEqual(self.session.device_calibration_active, already_calibrating)
                    if already_calibrating:
                        with self.assertRaisesRegex(EyeSessionError, 'active calibration'):
                            self.reply(1200, catalog())
                        self.assertEqual(self.service.state.value, 'failed')
                        self.assertEqual(self.last_command().opcode, 1200)
                    else:
                        self.reply(1200, catalog())
                        self.assertEqual(self.last_command().payload, blob(b'synthetic-profile'))
                        self.reply(1110)
                        self.reply(1670, pairs((1, 60), (2, 90)))
                        self.reply(1670, pairs((3, 60), (4, 90)))
                        self.assertEqual(self.last_command().payload[-18:], uint(4) + uint(90))
                        self.reply(1660)
                        self.start_stream()
                        self.assertEqual(self.session.startup_calibration_outcome, 'applied')
                        self.assertEqual(self.session.startup_frequency_outcome, 'applied')
                        self.service.stop()
                        self.reply(1230)
                    writes.append(tuple(self.transport.writes))
                    self.service.close()
            self.assertEqual(len(writes), 2)
            self.assertEqual(*writes)

    def test_live_profile_is_archived_and_restored_before_first_gaze_after_reconnect(self):
        self.connect()
        self.reply(1490)
        self.assertEqual(self.session.startup_calibration_outcome,'preserved_device')
        self.start_stream()
        self.service.enable_calibration_api(directory=self.root)
        handle = self.service.calibration_control.initial()
        control = self.service.calibration_control
        self.notify(7)
        self.reply(1100,blob(b'old'))
        self.assertEqual(self.local.load(),CalibrationArchive('serial',b'old',7))
        control.send(handle,8)
        self.service.step(11)
        self.reply(1010)
        self.assertEqual(control.result(handle).htc_error,0)
        control.send(handle,11)
        self.service.step(11)
        self.reply(1070)
        self.assertEqual(control.result(handle).htc_error,0)
        self.notify(42)
        self.assertEqual(self.last_command().opcode,1100)
        control.send(handle,12)
        # A newer notification invalidates the first read even if its reply arrives.
        self.notify(43)
        self.reply(1100,blob(b'obsolete'))
        self.assertEqual(self.local.load().profile_id,7)
        self.reply(1100,blob(b'new calibration'))
        self.assertEqual(self.last_command().opcode,1020)
        self.reply(1020)
        self.assertEqual(control.result(handle).htc_error,0)
        self.assertEqual(self.local.load(),CalibrationArchive('serial',b'new calibration',43))
        control.release(handle)
        self.service.stop()
        self.reply(1230)
        self.service.close()

        self.connect()
        self.reply(1490)
        self.assertEqual(self.session.state,SessionState.SYNCING_PROFILE)
        self.notify(7)
        self.assertEqual(self.last_command().payload,blob(b'new calibration'))
        self.assertEqual(self.frames,[])
        self.reply(1110)
        self.start_stream()
        self.service.enable_calibration_api(directory=self.root)
        self.notify(43)
        self.deliver(inner(0x53,0,0x505,event_wearable(123)))
        self.assertEqual([f.frame_sequence for f in self.frames],[123])
        self.assertEqual(self.last_command().opcode,1220)
        self.assertEqual(self.session.startup_calibration_outcome,'applied')

    def test_interactive_stop_reported_inactive_releases_handle_without_upload(self):
        for backend in ('python', 'rust'):
            if backend == 'rust' and not default_library().is_file():
                continue
            with self.subTest(backend=backend), patch.dict(os.environ, SRANIPAL_LINUX_WIRE=backend):
                self.connect()
                self.reply(1490)
                self.start_stream()
                self.notify(11)
                profile = CalibrationArchive('serial', b'other profile', 12)
                control = self.service.enable_calibration_control(restore_profile=profile)
                handle = control.initial()
                control.send(handle, 8)
                self.service.step(11)
                self.reply(1010)
                self.assertEqual(control.result(handle).htc_error, 0)
                self.deliver(inner(0x4e, 61, 1040))
                self.assertIs(self.session.device_calibration_active, True)

                for payload, inactive in ((b'extra', False), (b'', True)):
                    request = control.send(handle, 12)
                    self.service.step(11)
                    stop = self.last_command()
                    write_count = len(self.transport.writes)
                    self.deliver(inner(0x52, stop.message_id + 1, 1020, b'', 0x20000508))
                    self.assertIsNone(control.result(handle))
                    self.assertIs(self.session.device_calibration_active, True)
                    self.reply(1020, payload, status=0x20000508)
                    result = control.result(handle)
                    self.assertEqual((result.device_status, result.htc_error), (0x20000508, 1026))
                    self.assertEqual(result.stop_reported_inactive, inactive)
                    self.assertEqual(len(self.transport.writes), write_count)
                    self.assertEqual(self.session.device_calibration_active, not inactive)
                    if not inactive:
                        with self.assertRaises(RuntimeError):
                            control.release(handle, after_inactive_stop=request)

                self.assertEqual(self.session.calibration.state, CalibrationState.IDLE)
                with self.assertRaises(RuntimeError):
                    control.release(handle, after_inactive_stop=request - 1)
                control.release(handle, after_inactive_stop=request)
                handle = control.initial()
                control.send(handle, 8)
                self.service.step(11)
                self.reply(1010)
                self.assertEqual(control.result(handle).htc_error, 0)
                control.send(handle, 12)
                self.service.step(11)
                self.reply(1020, status=0x20000508)
                self.assertFalse(control.retire_on_disconnect())
                self.service.close()

    def test_id_change_while_stop_is_in_flight_cannot_restore_old_archive(self):
        self.archive(16)
        self.connect()
        self.notify(16)
        self.reply(1490)
        self.start_stream()
        self.service.enable_calibration_api(directory=self.root)
        control = self.service.calibration_control
        handle = control.initial()
        control.send(handle,8)
        self.service.step(11)
        self.reply(1010)
        self.assertEqual(control.result(handle).htc_error,0)
        control.send(handle,12)
        self.service.step(11)
        stop = self.last_command()
        self.assertEqual(stop.opcode,1020)
        self.deliver(inner(0x52,stop.message_id,1020)+inner(0x4e,51,3220,uint(17)))
        self.service.step(11)
        self.assertIsNone(control.result(handle))
        self.reply(1100,blob(b'current'))
        self.assertEqual(self.last_command().opcode,1100)
        self.assertEqual(control.result(handle).htc_error,0)
        self.assertEqual(self.local.load(),CalibrationArchive('serial',b'current',17))

    def test_reference_empty_profile_uses_start_then_stop_and_equal_ids_skip_writes(self):
        self.connect('reference')
        self.notify(27)
        self.reply(1490)
        self.reply(1010)
        self.reply(1020)
        self.start_stream()
        self.assertEqual(self.session.startup_calibration_outcome,'cleared')
        self.service.close()
        self.archive(27)
        self.connect('reference')
        self.notify(27)
        self.reply(1490)
        self.start_stream()
        self.assertEqual(self.session.startup_calibration_outcome,'unchanged')

    def test_lost_receive_or_expired_id_wait_never_resubmits_a_write(self):
        self.archive(12)
        self.connect()
        self.reply(1490)
        self.now += 31
        with self.assertRaisesRegex(EyeSessionError, 'No tracker calibration profile ID'):
            self.notify(99)
        self.assertFalse(self.session.startup_calibration_write_pending)
        self.assertEqual(self.last_command().opcode,1490)
        self.service.close()
        self.connect()
        self.notify(99)
        self.reply(1490)
        self.now += 31
        with self.assertRaisesRegex(EyeSessionError,'timed out'):
            self.reply(1110)
        self.assertTrue(self.session.startup_calibration_write_pending)
        self.assertEqual(self.last_command().opcode,1110)

    def test_failed_calibration_clear_does_not_start_tracking(self):
        for opcode in (1010,1020):
            with self.subTest(opcode=opcode):
                self.connect('reference')
                self.notify(33)
                self.reply(1490)
                if opcode == 1020:
                    self.reply(1010)
                with self.assertRaisesRegex(EyeSessionError,'status 7'):
                    self.reply(opcode,status=7)
                self.assertEqual(self.last_command().opcode,opcode)
                self.assertEqual(self.session.startup_calibration_outcome,'rejected')
                self.assertEqual(self.session.startup_calibration_write_pending,opcode==1020)
                self.assertEqual(self.frames,[])
                self.service.close()

    def test_explicit_stop_not_started_resumes_gaze_without_claiming_profile_clear(self):
        self.connect('reference')
        self.notify(33)
        self.reply(1490)
        self.reply(1010)
        self.deliver(inner(0x4e, 78, 1040))  # Earlier calibration-active observation.
        self.reply(1020, status=0x20000508)
        self.assertIs(self.session.device_calibration_active, False)
        self.assertEqual(self.session.device_calibration_profile_id, 33)
        self.assertEqual(self.session.startup_calibration_rejection_status, 0x20000508)
        self.assertEqual(self.session.startup_calibration_outcome, 'stop_reported_inactive')
        self.assertFalse(self.session.startup_calibration_write_pending)
        self.start_stream()
        self.assertFalse(self.local.path.exists())

    def test_refused_restore_keeps_local_profile_and_streams_on_the_tracker_profile(self):
        self.archive(8)
        original = self.local.path.read_bytes()
        self.connect()
        self.notify(33)
        self.reply(1490)
        self.reply(1110, status=0x20000508)
        self.assertEqual(self.session.startup_calibration_rejection_status, 0x20000508)
        self.assertEqual(self.session.startup_calibration_outcome, 'rejected')
        self.assertFalse(self.session.startup_calibration_write_pending)
        self.start_stream()
        self.service.enable_calibration_api(directory=self.root)
        self.notify(33)
        self.assertEqual(self.last_command().opcode, 1220)
        self.assertEqual(self.local.path.read_bytes(), original)

    def test_malformed_refusal_does_not_settle_the_startup_write(self):
        self.archive(8)
        self.connect()
        self.notify(33)
        self.reply(1490)
        with self.assertRaisesRegex(EyeSessionError, 'acknowledgment data'):
            self.reply(1110, b'x', status=0x20000508)
        self.assertTrue(self.session.startup_calibration_write_pending)
        self.assertIsNone(self.session.startup_calibration_rejection_status)
        self.assertEqual(self.last_command().opcode, 1110)

    def test_active_calibration_and_zero_profile_notifications(self):
        self.archive(4)
        self.connect()
        self.notify(0)
        self.deliver(inner(0x4e,52,1040))
        with self.assertRaisesRegex(EyeSessionError,'active calibration'):
            self.reply(1490)
        self.assertFalse(self.session.startup_calibration_write_pending)
        self.service.close()
        self.connect()
        self.notify(4)
        self.reply(1490)
        self.start_stream()
        self.service.enable_calibration_api(directory=self.root)
        self.notify(0)
        self.assertEqual(self.last_command().opcode,1220)
        self.assertEqual(self.local.load().profile_id,4)

    def test_unknown_or_wrong_profile_never_overwrites_the_tracker(self):
        CalibrationArchive('other',b'foreign',12).save(self.local.path)
        self.connect()
        self.notify(31)
        with self.assertRaisesRegex(ValueError,'identity mismatch'):
            self.reply(1490)
        self.assertEqual(self.last_command().opcode,1490)
        self.assertFalse(self.session.startup_calibration_write_pending)

    def test_failed_changed_profile_save_preserves_archive_and_prevents_stale_restore(self):
        self.archive(5)
        self.connect()
        self.notify(5)
        self.reply(1490)
        self.start_stream()
        self.service.enable_calibration_api(directory=self.root)
        control = self.service.calibration_control
        handle = control.initial()
        control.send(handle,8)
        self.service.step(11)
        self.reply(1010)
        self.assertEqual(control.result(handle).htc_error,0)
        self.notify(9)
        control.send(handle,12)
        self.reply(1100,status=17)
        self.reply(1020)
        result = control.result(handle)
        self.assertEqual((result.device_status,result.outcome),(0,'rejected'))
        self.assertIn('17',result.detail)
        self.assertEqual(self.last_command().opcode,1020)
        self.assertEqual(self.local.load(),CalibrationArchive('serial',b'old',5))

    def test_successful_explicit_snapshot_recovers_failed_background_generation(self):
        self.archive(5)
        self.connect()
        self.notify(5)
        self.reply(1490)
        self.start_stream()
        control = self.service.enable_calibration_control(restore_profile=self.local)
        handle = control.initial()
        self.notify(12)
        self.reply(1100, status=17)
        monitor = self.service.calibration_dispatcher.changed_profile
        self.assertIn('17',monitor.error)
        self.assertEqual(self.local.load().profile_id,5)
        failed = control.save_local(handle)
        self.service.step(self.now+1)
        self.now += 31
        self.service.step(self.now+1)
        request_id, result = control.result_entry(handle)
        self.assertEqual((request_id,result.outcome),(failed,'rejected'))
        self.assertIn('17',monitor.error)
        self.assertEqual(self.local.load().profile_id,5)
        control.save_local(handle)
        self.service.step(self.now+1)
        self.reply(1100,blob(b'new profile'))
        self.assertEqual(control.result(handle).outcome,'acknowledged')
        self.assertIsNone(monitor.error)
        self.assertEqual(self.local.load(),CalibrationArchive('serial',b'new profile',12))
        for command, opcode in ((8,1010),(12,1020)):
            control.send(handle,command)
            self.service.step(self.now+1)
            self.reply(opcode)
            self.assertEqual(control.result(handle).htc_error,0)
        self.assertEqual(self.last_command().opcode,1020)
        control.release(handle)

    def test_queued_device_property_waits_for_background_profile_read(self):
        from sranipal_linux.eye_device_control import EyeDeviceControlServer
        self.connect()
        self.reply(1490)
        self.start_stream()
        self.service.enable_calibration_api(directory=self.root)
        server = EyeDeviceControlServer(self.session,directory=self.root)
        self.service.device_control_server = server
        self.notify(15)
        self.assertEqual(self.last_command().opcode,1100)
        token = server.submit('query','output_frequency')['request_id']
        server.advance()
        self.assertEqual(server.result(token)['outcome'],'queued')
        self.reply(1100,blob(b'current'))
        self.assertEqual(self.last_command().opcode,1610)

    def test_snapshot_timeout_allows_the_waiting_user_command(self):
        self.connect()
        self.reply(1490)
        self.start_stream()
        self.service.enable_calibration_api(directory=self.root)
        control = self.service.calibration_control
        handle = control.initial()
        self.notify(15)
        control.send(handle,8)
        self.now += 31
        self.service.step(self.now+1)
        self.assertEqual(self.last_command().opcode,1010)
        self.reply(1010)
        self.assertEqual(control.result(handle).htc_error,0)
        self.assertEqual(self.session.calibration.state,CalibrationState.ACTIVE)
        self.assertIsNone(self.local.load())
