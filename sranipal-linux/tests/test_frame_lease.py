import ctypes as C
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.frames import EyeDataV2,LipWire,LipWireV1,publish
from sranipal_linux.eye_service import EyeService
from test_eye_service import FakeSession
from test_eye_runtime import packet,pair,sample

class Pipeline:
    def process(self,image,measurement,**kwargs):
        result=EyeDataV2();result.frame_sequence=kwargs['frame_sequence'];result.timestamp=kwargs['timestamp_ms'];return result

class FrameLeaseTests(unittest.TestCase):
    def test_exclusive_writers_and_owned_frame_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            publish(EyeDataV2(),directory=directory)
            first=FrameLease(('eye',),directory=directory)
            try:
                self.assertFalse((Path(directory)/'eye.frame').exists())
                first(EyeDataV2())
                with self.assertRaises(RuntimeError):FrameLease(('eye',),directory=directory)
                self.assertTrue((Path(directory)/'eye.frame').exists())
            finally:first.close()
            self.assertFalse((Path(directory)/'eye.frame').exists())
            with FrameLease(('eye',),directory=directory) as second:second(EyeDataV2())
            self.assertFalse((Path(directory)/'eye.frame').exists())

    def test_does_not_remove_a_replacement_from_another_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            writer=FrameLease(('eye',),directory=directory);writer(EyeDataV2())
            sample=EyeDataV2();sample.frame_sequence=23;publish(sample,directory=directory)
            writer.close()
            self.assertTrue((Path(directory)/'eye.frame').exists())

    def test_partial_invalidation_retires_both_versions_and_retries_the_failed_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            with FrameLease(('lip', 'lip-v1'), directory=directory) as writer:
                writer(LipWire())
                writer(LipWireV1())
                modern = Path(directory) / 'lip.frame'
                legacy = Path(directory) / 'lip-v1.frame'
                unlink = Path.unlink

                def fail_modern(path):
                    if path == modern:
                        raise PermissionError('failed to retire modern output')
                    return unlink(path)

                with patch.object(Path, 'unlink', fail_modern), self.assertRaises(PermissionError):
                    writer.invalidate()
                self.assertTrue(modern.exists())
                self.assertFalse(legacy.exists())
                writer.invalidate()
                self.assertFalse(modern.exists())
                writer(LipWire())
                # A non-cooperating publisher can still replace the inode.
                publish(LipWire(), directory=directory)
                writer.invalidate()
                self.assertTrue(modern.exists())
            self.assertTrue(modern.exists())

    def test_partial_multi_lock_failure_does_not_invalidate_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            with FrameLease(('lip-v1',),directory=directory) as first:
                first(LipWireV1())
                with self.assertRaises(RuntimeError):FrameLease(('lip','lip-v1'),directory=directory)
                self.assertTrue((Path(directory)/'lip-v1.frame').exists())
                with FrameLease(('lip',),directory=directory) as second:second(LipWire())

    def test_service_close_invalidates_native_frame_immediately(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.Initial.argtypes=[C.c_int,C.c_void_p]
        native.GetEyeData_v2.argtypes=[C.POINTER(EyeDataV2)]
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            session=FakeSession();service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',
                sync_interval=5,pipeline=Pipeline(),clock=lambda:0.,clock_ns=lambda:0)
            try:
                service.start();session.events=[packet(0x508,pair(1)),packet(0x505,sample(1))];service.step(10)
                self.assertEqual(native.Initial(2,None),0)
                self.assertEqual(native.GetEyeData_v2(C.byref(EyeDataV2())),0)
                service.close()
                self.assertEqual(native.GetEyeData_v2(C.byref(EyeDataV2())),13)
            finally:service.close();native.Release(2)
