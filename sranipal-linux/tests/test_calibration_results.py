import json
from pathlib import Path
import struct
import tempfile
import unittest
from sranipal_linux.calibration import CalibrationReply,CalibrationSession,CalibrationState
from sranipal_linux.calibration_results import CalibrationArchive,decode_calibration_result

class CalibrationResultTests(unittest.TestCase):
    def test_result_schemas_and_device_errors(self):
        for opcode in (1010,1020,1030,1031,1060,1070,1080,1081,1110):
            self.assertEqual(decode_calibration_result(CalibrationReply(1,opcode,0)).status,0)
            with self.assertRaises(ValueError):decode_calibration_result(CalibrationReply(1,opcode,0,b'extra'))
        value=decode_calibration_result(CalibrationReply(1,1071,0,b'\x02'+struct.pack('>II',4,0xffffffff)))
        self.assertEqual(value.per_eye_result,0xffffffff)
        self.assertEqual(decode_calibration_result(CalibrationReply(1,1100,4,b'unknown error data')).status,4)

    def test_blob_is_preserved_and_malformed_responses_rejected(self):
        blob=bytes(range(256))
        body=b'\x15'+struct.pack('>II',len(blob)+4,len(blob))+blob
        self.assertEqual(decode_calibration_result(CalibrationReply(1,1100,0,body)).blob,blob)
        for bad in (body[:-1],body+b'x',b'\x14'+body[1:],b'',body[:5]+bytes(4)+blob):
            with self.assertRaises(ValueError):decode_calibration_result(CalibrationReply(1,1100,0,bad))

    def test_platform_per_eye_mapping_preserves_raw(self):
        for raw,expected in ((0,3),(1,1),(2,2),(3,3),(4,3),(0xffffffff,3)):
            result=decode_calibration_result(CalibrationReply(1,1071,0,b'\x02'+struct.pack('>II',4,raw)))
            self.assertEqual(result.per_eye_result,raw)
            self.assertEqual(result.platform_per_eye_result,expected)
        self.assertIsNone(decode_calibration_result(CalibrationReply(1,1070,0)).platform_per_eye_result)
        self.assertIsNone(decode_calibration_result(CalibrationReply(1,1071,4)).platform_per_eye_result)

    def test_malformed_reply_does_not_commit_session(self):
        session=CalibrationSession()
        command=session.start()
        with self.assertRaises(ValueError):session.accept(CalibrationReply(command.message_id,command.opcode,0,b'x'))
        self.assertEqual(session.state,CalibrationState.WAITING)
        self.assertIsNotNone(session.pending)
        session.accept(CalibrationReply(command.message_id,command.opcode,0))
        self.assertEqual(session.state,CalibrationState.ACTIVE)

    def test_failed_snapshot_can_be_saved_again_at_the_same_path(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'snapshot.json'
            archive=CalibrationArchive('tracker',b'calibration')
            def interrupted_write(data,stream,**kwargs):
                stream.write('{"partial":')
                stream.flush()
                self.assertFalse(path.exists())
                raise OSError('interrupted snapshot')
            with patch('sranipal_linux.calibration_results.json.dump',interrupted_write):
                with self.assertRaises(OSError):archive.save(path)
            self.assertEqual(list(path.parent.iterdir()),[])
            archive.save(path)
            self.assertEqual(CalibrationArchive.load(path,device_identity='tracker'),archive)

    def test_competing_snapshot_writers_publish_one_complete_profile(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'snapshot.json'
            start=Barrier(2)
            def save(blob):
                archive=CalibrationArchive('tracker',blob)
                start.wait(timeout=5)
                try:archive.save(path)
                except FileExistsError:return None
                return archive
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(save,(b'first',b'second')))
            self.assertEqual(results.count(None),1)
            self.assertIn(CalibrationArchive.load(path,device_identity='tracker'),results)
            self.assertEqual(list(path.parent.iterdir()),[path])

    def test_archive_round_trip_identity_checksum_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'calibration.json'
            archive=CalibrationArchive('headset-serial-1',bytes(range(256)))
            archive.save(path)
            self.assertEqual(CalibrationArchive.load(path,device_identity='headset-serial-1'),archive)
            with self.assertRaises(FileExistsError):archive.save(path)
            with self.assertRaises(ValueError):CalibrationArchive.load(path,device_identity='headset-serial-2')
            data=json.loads(path.read_text());data['sha256']='0'*64;path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):CalibrationArchive.load(path,device_identity='headset-serial-1')

    def test_linux_snapshot_can_drive_conditional_restore_in_a_new_session(self):
        from test_calibration_dispatcher import Session
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        from sranipal_linux.calibration_maintenance import CalibrationMaintenance
        from sranipal_linux.eye_service_cli import parser, _load_restore_profile
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'profile.json'
            source = Session()
            source.device_calibration_profile_id = 41
            source.calibration_profile_generation = 1
            maintenance = CalibrationMaintenance(source)
            request = maintenance.retrieve(path)
            body = b'\x15' + struct.pack('>II', 7, 3) + b'abc'
            source.calibration.accept(CalibrationReply(request.message_id, request.opcode, 0, body))
            self.assertIsNone(maintenance.advance().storage_error)
            args = parser().parse_args(['--device','auto','--channel','auto','--info-method','read',
                '--response-profile','platform-service','--clock-method','ctrl1','--sync-interval','2',
                '--calibration-api','--calibration-restore-archive',str(path),'--calibration-restore-serial','device-1'])
            for current_id in (41, 42):
                session = Session()
                session.device_calibration_profile_id = current_id
                dispatcher = CalibrationDispatcher(session)
                dispatcher.set_stop_restore_profile(_load_restore_profile(args))
                for command in (8, 12):
                    dispatcher.submit(command)
                    dispatcher.advance()
                    session.reply()
                    dispatcher.advance()
                    if command == 8:
                        dispatcher.take_result()
                if current_id == 42:
                    self.assertEqual(session.calls[-1], ('apply', (b'abc',)))
                    session.reply()
                    dispatcher.advance()
                else:
                    self.assertEqual(session.calls[-1], ('stop', ()))
                self.assertEqual(dispatcher.take_result().htc_error, 0)
            data = json.loads(path.read_text())
            data['profile_id'] = 99
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError,'checksum'):
                _load_restore_profile(args)

    def test_v2_profile_cannot_supply_data_for_another_local_profile_id(self):
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        bound = CalibrationArchive('serial', b'profile from A', 7)
        for device_id in (8, 12):
            with self.subTest(device_id=device_id), self.assertRaisesRegex(ValueError, 'profile ID'):
                CalibrationRestorePlan(device_id, 8, bound)
        legacy = CalibrationArchive('serial', b'opaque profile')
        self.assertEqual(CalibrationRestorePlan(12, 8, legacy).blob_for('serial'), legacy.blob)

    def test_changed_profile_during_retrieval_saves_only_opaque_archive(self):
        from test_calibration_dispatcher import Session
        from sranipal_linux.calibration_maintenance import CalibrationMaintenance
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'profile.json'
            session = Session()
            session.device_calibration_profile_id = 7
            session.calibration_profile_generation = 1
            maintenance = CalibrationMaintenance(session)
            request = maintenance.retrieve(path)
            session.calibration_profile_generation += 2
            body = b'\x15' + struct.pack('>II', 5, 1) + b'A'
            session.calibration.accept(CalibrationReply(request.message_id, request.opcode, 0, body))
            self.assertIsNone(maintenance.advance().storage_error)
            archive = CalibrationArchive.load(path, device_identity='device-1')
            self.assertEqual(archive.blob, b'A')
            self.assertIsNone(archive.profile_id)

    def test_local_profile_saved_replaced_and_resolved_at_stop(self):
        import os
        from unittest.mock import patch
        from test_calibration_dispatcher import Session
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        from sranipal_linux.calibration_maintenance import CalibrationMaintenance
        from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, XDG_STATE_HOME=directory):
            source = Session()
            source.device_calibration_profile_id = 42
            source.calibration_profile_generation = 1
            local = LocalCalibrationProfile.for_device('device-1')
            target = Session()
            target.device_calibration_profile_id = 99
            dispatcher = CalibrationDispatcher(target)
            dispatcher.set_stop_restore_profile(local)
            self.assertIsNone(local.restore_plan(target))
            maintenance = CalibrationMaintenance(source)
            for blob, changed in ((b'prior', False), (b'latest', False), (b'stale', True)):
                request = maintenance.save_local()
                body = b'\x15' + struct.pack('>II', len(blob)+4, len(blob)) + blob
                if changed:
                    source.calibration_profile_generation += 1
                source.calibration.accept(CalibrationReply(request.message_id,request.opcode,0,body))
                self.assertEqual(maintenance.advance().storage_error is not None, changed)
            for command in (8, 12):
                dispatcher.submit(command)
                dispatcher.advance()
                target.reply()
                dispatcher.advance()
                if command == 8:
                    dispatcher.take_result()
            self.assertEqual(target.calls[-1], ('apply', (b'latest',)))
            target.reply()
            dispatcher.advance()
            self.assertEqual(dispatcher.take_result().htc_error, 0)
            self.assertIsNone(LocalCalibrationProfile.for_device('other').restore_plan(target))
            local.path.unlink()
            os.mkfifo(local.path)
            with self.assertRaisesRegex(ValueError, 'regular file'):
                local.restore_plan(target)
            local.path.unlink()
            local.path.write_text('corrupt')
            for command in (8, 12):
                dispatcher.submit(command)
                dispatcher.advance()
                target.reply()
                dispatcher.advance()
                result = dispatcher.take_result()
            self.assertEqual((result.outcome, result.htc_error), ('acknowledged', 0))
            self.assertIn('Local calibration profile unavailable', result.detail)
            self.assertEqual(target.calls[-1], ('stop', ()))

    def test_replaced_retrieval_cannot_save_another_transactions_blob(self):
        from test_calibration_dispatcher import Session
        from sranipal_linux.calibration_maintenance import CalibrationMaintenance
        with tempfile.TemporaryDirectory() as directory:
            session = Session()
            maintenance = CalibrationMaintenance(session)
            path = Path(directory)/'snapshot.json'
            first = maintenance.retrieve(path)
            session.reply(17)
            second = session.calibrate('retrieve')
            body = b'\x15' + struct.pack('>II', 7, 3) + b'xyz'
            session.calibration.accept(CalibrationReply(second.message_id, second.opcode, 0, body))
            self.assertNotEqual(first.message_id, second.message_id)
            update = maintenance.advance()
            self.assertFalse(update.accepted)
            self.assertIsNone(update.device_status)
            self.assertIn('matching response', update.read_error)
            self.assertFalse(maintenance.uncertain)
            self.assertIsNone(maintenance.pending)
            self.assertFalse(path.exists())
            third = maintenance.retrieve(path)
            self.assertNotEqual(second.message_id, third.message_id)
            self.assertEqual([op for op, _ in session.calls], ['retrieve', 'retrieve', 'retrieve'])
