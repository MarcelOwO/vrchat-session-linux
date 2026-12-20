"""Original Stop tolerates local lookup failure, preserving device failures."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.calibration import CalibrationReply, CalibrationState
from sranipal_linux.calibration_control import CalibrationControl
from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
from test_calibration_dispatcher import Session
from test_eye_session import blob


class StopLookupTests(unittest.TestCase):
    def setup_control(self, directory, *, monitor=True):
        session = Session()
        session.device_calibration_profile_id = 1
        session.calibration_profile_generation = 1
        session.startup_profile_generation = None
        profile = LocalCalibrationProfile('device-1', Path(directory) / 'local.json')
        dispatcher = CalibrationDispatcher(session)
        dispatcher.set_stop_restore_profile(profile)
        if monitor:
            dispatcher.track_profile_changes(profile)
        control = CalibrationControl(dispatcher)
        handle = control.initial()
        control.send(handle, 8)
        dispatcher.advance()
        session.reply()
        dispatcher.advance()
        self.assertEqual(control.result(handle).htc_error, 0)
        return session, profile, dispatcher, control, handle

    def stop(self, session, dispatcher, control, handle, status=0):
        control.send(handle, 12)
        dispatcher.advance()
        self.assertEqual(session.calibration.pending.operation, 'stop')
        session.reply(status)
        dispatcher.advance()
        return control.result(handle)

    def test_failed_local_lookup_confirms_stop_and_releases_handle(self):
        for failure in ('unreadable', 'corrupt', 'deeply_nested', 'wrong_identity', 'invalid_checksum'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, ExitStack() as resources:
                path = Path(directory) / 'local.json'
                if failure == 'unreadable':
                    resources.enter_context(patch.object(LocalCalibrationProfile, 'load',
                                                        side_effect=PermissionError('Local profile denied')))
                elif failure == 'corrupt':
                    path.write_text('{broken JSON')
                elif failure == 'deeply_nested':
                    # Bounded storage can still exceed the JSON decoder's
                    # nesting limit (which is higher on Python 3.14).
                    path.write_text('[' * 100_000 + '0' + ']' * 100_000)
                else:
                    CalibrationArchive('other' if failure == 'wrong_identity' else 'device-1', b'profile', 2).save(path)
                    if failure == 'invalid_checksum':
                        path.write_text(path.read_text().replace('"profile_id": 2', '"profile_id": 3'))
                original_bytes = path.read_bytes() if path.exists() else None
                session, profile, dispatcher, control, handle = self.setup_control(directory)
                self.assertIsNotNone(dispatcher.changed_profile.lookup_error)
                result = self.stop(session, dispatcher, control, handle)
                self.assertEqual((result.outcome, result.device_status, result.htc_error), ('acknowledged', 0, 0))
                self.assertIn('Local calibration profile unavailable', result.detail)
                self.assertEqual(session.calibration.state, CalibrationState.IDLE)
                self.assertEqual([call[0] for call in session.calls], ['start', 'stop'])
                self.assertEqual(path.read_bytes() if path.exists() else None, original_bytes)
                control.release(handle)
                next_handle = control.initial()
                self.assertNotEqual(next_handle, handle)
                control.release(next_handle)

    def test_valid_local_restore_still_waits_for_apply_and_reports_its_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            CalibrationArchive('device-1', b'saved', 2).save(Path(directory) / 'local.json')
            session, _, dispatcher, control, handle = self.setup_control(directory, monitor=False)
            self.assertIsNone(self.stop(session, dispatcher, control, handle))
            self.assertEqual(session.calls[-1], ('apply', (b'saved',)))
            session.reply(0x20000508)
            dispatcher.advance()
            result = control.result(handle)
            self.assertEqual((result.device_status, result.followup_status, result.htc_error), (0, 0x20000508, 1026))

    def test_lookup_fallback_does_not_mask_device_stop_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'local.json').write_text('invalid')
            session, _, dispatcher, control, handle = self.setup_control(directory)
            result = self.stop(session, dispatcher, control, handle, 0x20000502)
            self.assertEqual((result.device_status, result.htc_error), (0x20000502, -2))
            self.assertEqual(session.calibration.state, CalibrationState.ACTIVE)
            with self.assertRaises(RuntimeError):
                control.release(handle)
            result = self.stop(session, dispatcher, control, handle, 0x20000508)
            self.assertEqual((result.device_status, result.htc_error), (0x20000508, 1026))
            self.assertEqual(session.calibration.state, CalibrationState.IDLE)
            control.release(handle)

    def test_background_retrieve_and_storage_errors_still_fail_stop(self):
        for failure in ('retrieve', 'interrupted', 'storage'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, ExitStack() as resources:
                path = Path(directory, 'local.json')
                CalibrationArchive('device-1', b'old', 1).save(path)
                old = path.read_bytes()
                session, _, dispatcher, control, handle = self.setup_control(directory)
                session.device_calibration_profile_id = 2
                session.calibration_profile_generation += 1
                control.send(handle, 12)
                dispatcher.advance()
                pending = session.calibration.pending.command
                self.assertEqual(pending.opcode, 1100)
                if failure == 'storage':
                    resources.enter_context(patch.object(CalibrationArchive, 'save', side_effect=OSError('disk full')))
                if failure == 'interrupted':
                    session.calibration.transport_failed()
                else:
                    session.calibration.accept(CalibrationReply(pending.message_id, 1100,
                        0x20000508 if failure == 'retrieve' else 0, b'' if failure == 'retrieve' else blob(b'new')))
                dispatcher.advance()
                self.assertEqual(session.calibration.pending.operation, 'stop')
                self.assertEqual(path.read_bytes(), old)
                # A lookup failure after a real device or storage failure
                # must not turn that failure into successful Stop.
                path.write_text('broken after retrieval')
                session.reply()
                dispatcher.advance()
                result = control.result(handle)
                self.assertEqual((result.outcome, result.device_status, result.htc_error), ('rejected', 0, None))
                self.assertIsNone(dispatcher.changed_profile.lookup_error)
                self.assertEqual(path.read_text(), 'broken after retrieval')

    def test_unknown_device_id_is_not_a_local_lookup_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            CalibrationArchive('device-1', b'saved', 2).save(Path(directory) / 'local.json')
            session, _, dispatcher, control, handle = self.setup_control(directory, monitor=False)
            session.device_calibration_profile_id = None
            result = self.stop(session, dispatcher, control, handle)
            self.assertEqual((result.outcome, result.htc_error), ('rejected', None))
            self.assertIn('No device calibration profile ID observed', result.detail)
            self.assertEqual([call[0] for call in session.calls], ['start', 'stop'])

    def test_explicit_archive_and_startup_validation_remain_strict(self):
        from sranipal_linux.eye_session import EyeSession
        from test_eye_device_control import QueryLink

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, XDG_STATE_HOME=directory):
            profile = LocalCalibrationProfile.for_device('device-1')
            profile.path.parent.mkdir(parents=True)
            profile.path.write_text('broken profile')
            with self.assertRaises(ValueError):
                profile.restore_plan(Session())
            with self.assertRaises(ValueError):
                CalibrationArchive.load(profile.path, device_identity='device-1')
            session = EyeSession(QueryLink(), response_profile='platform-service', startup_calibration='saved-profile')
            session.unit_info = {'serial': 'device-1'}
            with self.assertRaises(ValueError):
                session._begin_profile_sync()


if __name__ == '__main__':
    unittest.main()
