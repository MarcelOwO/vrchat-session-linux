import ctypes
import os
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch


@unittest.skipUnless(os.getenv("SRANIPAL_TEST_LIBRARY"), "Native library required")
class DisabledEyeTests(unittest.TestCase):
    def test_reference_user_config_gates_legacy_start_and_caches_eye_enable(self):
        import tempfile
        from pathlib import Path
        from sranipal_linux.frames import EyeDataV2, publish
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'SRanipalConfig.ini'
            agreement = Path(directory)/'sranipal-linux-dashboard'
            agreement.write_text('#!/bin/sh\nexit 0\n')
            agreement.chmod(0o700)
            with patch.dict(os.environ, PATH=directory, SRANIPAL_LINUX_USER_CONFIG=str(path),
                            SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_EYE_ENABLED="1"):
                try:
                    self.assertEqual(lib.Initial(0,None),1035)
                    for encoding in ('utf-8-sig','utf-16'):
                        with self.subTest(encoding=encoding):
                            path.write_text('[UserConfig]\nEnableEyeTracking=1\nAcceptEULA=0\n',encoding=encoding)
                            self.assertEqual(lib.Initial(0,None),1035)
                            path.write_text('[UserConfig]\nAcceptEULA=1\n[Other]\nEnableEyeTracking=1\n',encoding=encoding)
                            self.assertEqual(lib.Initial(0,None),1034)
                            self.assertEqual(lib.GetEyeParameter(None),1034)
                            path.write_text('[userconfig]\r\nAcceptEULA=1\r\nEnableEyeTracking = 1\r\n',encoding=encoding)
                            self.assertEqual(lib.GetEyeParameter(None),1034)
                            publish(EyeDataV2())
                            self.assertEqual(lib.Initial(0,None),0)
                            result = EyeDataV2()
                            self.assertEqual(lib.Initial(2,None),0)
                            self.assertEqual(lib.GetEyeData_v2(ctypes.byref(result)),0)
                            path.write_text('[UserConfig]\nEnableEyeTracking=0\n',encoding=encoding)
                            self.assertEqual(lib.EyeCalibration_Initial(None),1034)
                            self.assertEqual(lib.GetEyeData_v2(ctypes.byref(result)),1034)
                            path.write_text('[UserConfig]\nEnableEyeTracking=1\n',encoding=encoding)
                            self.assertEqual(lib.EyeCalibration_Initial(None),1004)
                            lib.Release(0)
                            lib.Release(2)
                finally:
                    lib.Release(0)
                    lib.Release(2)

    def test_disabled_return_precedes_pointer_and_initialization_checks(self):
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        with patch.dict(os.environ, SRANIPAL_LINUX_EYE_ENABLED="0"):
            for name in ("GetEyeData", "GetEyeData_v2", "GetEyeParameter",
                         "IsUserNeedCalibration", "EyeCalibration_Initial"):
                with self.subTest(name=name):
                    self.assertEqual(getattr(lib, name)(None), 1034)
            self.assertEqual(lib.EyeCalibration_Release(-1), 1034)
            self.assertEqual(lib.EyeCalibration_SendCommand(-1, -1, None, 0), 1034)
            class Parameter(ctypes.Structure):
                _fields_ = [("sensitivity", ctypes.c_double)]
            self.assertEqual(lib.SetEyeParameter(Parameter(float("nan"))), 1034)
            error = ctypes.c_int32(-12345)
            lib.EyeCalibration_GetLastCommandError.restype = ctypes.c_uint8
            self.assertEqual(lib.EyeCalibration_GetLastCommandError(-1, ctypes.byref(error)), 1)
            self.assertEqual(error.value, -12345)
            self.assertNotEqual(lib.GetEyeDataAndImage(None, None, None), 1034)
