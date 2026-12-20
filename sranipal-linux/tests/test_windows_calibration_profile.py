import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from sranipal_linux.windows_calibration_profile import WindowsCalibrationProfile

def profile(identity=42,blob=b'calibration',metadata=b'\x01\x00'):
    payload=struct.pack('<I',identity)+blob
    return struct.pack('<I',len(metadata))+metadata+struct.pack('<I',len(payload))+payload

class WindowsCalibrationProfileTests(unittest.TestCase):
    def test_import_and_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'calibration.setpm';path.write_bytes(profile())
            record=WindowsCalibrationProfile.load(path,device_identity='serial')
        self.assertEqual((record.profile_id,record.metadata,record.archive.blob),(42,b'\x01\x00',b'calibration'))
        plan=record.restore_plan(SimpleNamespace(device_calibration_profile_id=12))
        self.assertEqual(plan.blob_for('serial'),b'calibration')
        with self.assertRaises(ValueError):plan.blob_for('other')
        with self.assertRaises(ValueError):record.restore_plan(SimpleNamespace(device_calibration_profile_id=None))

    def test_profile_fifo_is_rejected_without_waiting_for_a_writer(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'calibration.setpm'
            os.mkfifo(path)
            with self.assertRaisesRegex(ValueError, 'regular file'):
                WindowsCalibrationProfile.load(path, device_identity='serial')

    def test_rejects_invalid_version_lengths_and_trailing_bytes(self):
        good=profile()
        inputs=(good[:3],good[:-1],good+b'\0',profile(metadata=b'\x02'),
                struct.pack('<I',0)+b'\0'*8,struct.pack('<I',0xffffffff)+b'\0'*8,
                profile(blob=b''))
        for value in inputs:
            with self.subTest(value=value),self.assertRaises(ValueError):
                WindowsCalibrationProfile.decode(value,device_identity='serial')

    def test_imported_profile_drives_explicit_acknowledged_restore(self):
        from test_calibration_dispatcher import Session
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        session=Session();session.unit_info={'serial':'serial'};session.device_calibration_profile_id=7
        record=WindowsCalibrationProfile.decode(profile(),device_identity='serial')
        box=CalibrationDispatcher(session)
        box.submit(8);box.advance();session.reply();box.advance();box.take_result()
        box.set_stop_restore_plan(record.restore_plan(session))
        box.submit(12);box.advance();session.reply();box.advance()
        self.assertEqual(session.calls[-1],('apply',(b'calibration',)))
        session.reply();box.advance()
        self.assertEqual(box.take_result().htc_error,0)

    def test_configured_profile_uses_latest_device_id_at_stop(self):
        from test_calibration_dispatcher import Session
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        session=Session();session.unit_info={'serial':'serial'};session.device_calibration_profile_id=7
        record=WindowsCalibrationProfile.decode(profile(),device_identity='serial')
        box=CalibrationDispatcher(session);box.set_stop_restore_profile(record)
        box.submit(8);box.advance();session.reply();box.advance();box.take_result()
        # The device ID changes during calibration and matches the local profile.
        session.device_calibration_profile_id=42
        box.submit(12);box.advance();session.reply();box.advance()
        self.assertEqual(box.take_result().htc_error,0)
        self.assertNotIn('apply',[x[0] for x in session.calls])

    def test_configured_profile_requires_known_id_and_matching_serial(self):
        from test_calibration_dispatcher import Session
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        session=Session();session.unit_info={'serial':'different'};session.device_calibration_profile_id=None
        record=WindowsCalibrationProfile.decode(profile(),device_identity='serial')
        box=CalibrationDispatcher(session)
        with self.assertRaises(ValueError):box.set_stop_restore_profile(record)
        session.unit_info={'serial':'serial'};box.set_stop_restore_profile(record)
        box.submit(8);box.advance();session.reply();box.advance();box.take_result()
        box.submit(12);box.advance();session.reply();box.advance()
        self.assertEqual(box.take_result().outcome,'rejected')
        self.assertNotIn('apply',[x[0] for x in session.calls])
