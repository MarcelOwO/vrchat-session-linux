"""Synthetic transport/ABI tests; these do not demonstrate hardware tracking."""
import ctypes as C
import os
from pathlib import Path
import struct
import tempfile
import time
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch

from sranipal_linux.frames import EyeData, EyeDataV2, LipWire, LipWireV1, LipDataV2, SingleEye, Verbose, publish

from sranipal_linux.frames import LipDataV1 as LegacyLipData

class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = C.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        cls.lib.Initial.argtypes = [C.c_int32, C.c_void_p]
        cls.lib.Release.argtypes = [C.c_int32]
        cls.lib.GetEyeData_v2.argtypes = [C.POINTER(EyeDataV2)]
        cls.lib.GetEyeData.argtypes = [C.POINTER(EyeData)]
        cls.lib.GetStatus.argtypes = [C.c_int32,C.POINTER(C.c_int32)]
        cls.lib.GetLipData_v2.argtypes = [C.POINTER(LipDataV2)]
        cls.lib.GetLipData.argtypes = [C.POINTER(LegacyLipData)]
        cls.lib.SRanipal_GetSystemTime.argtypes = [C.POINTER(C.c_int64)]
        cls.lib.SRanipal_GetVersion.argtypes = [C.POINTER(C.c_char_p)]

    def setUp(self):
        hid_mode = patch.dict(os.environ, SRANIPAL_LINUX_HID_NODE="frame")
        hid_mode.start()
        self.addCleanup(hid_mode.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.previous = os.environ.get("SRANIPAL_LINUX_FRAME_DIR")
        os.environ["SRANIPAL_LINUX_FRAME_DIR"] = self.tmp.name
        self.lib.Release(2)
        self.lib.Release(3)
        self.lib.Release(1)
        self.lib.Release(0)

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("SRANIPAL_LINUX_FRAME_DIR", None)
        else:
            os.environ["SRANIPAL_LINUX_FRAME_DIR"] = self.previous
        self.tmp.cleanup()

    def test_abi(self):
        self.assertEqual([C.sizeof(x) for x in (SingleEye, Verbose, EyeDataV2, LipDataV2)], [48,200,240,256])
        self.assertEqual(EyeDataV2.verbose.offset, 16)
        self.assertEqual(EyeDataV2.left_expression.offset, 216)
        self.assertEqual(LipDataV2.weights.offset, 16)

    def test_no_device_does_not_claim_tracking(self):
        self.assertEqual(self.lib.Initial(2, None), 1023)
        self.assertEqual(self.lib.IsViveProEye(), 0)
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(EyeDataV2())), -2)
        self.assertEqual(self.lib.Initial(0, None), 1023)
        self.assertEqual(self.lib.Initial(4, None), 1)
        self.assertEqual(self.lib.GetEyeData_v2(None), -2)

    def test_status_reports_only_initialized_and_fresh_transport(self):
        status=C.c_int32(99)
        self.assertEqual(self.lib.GetStatus(0,C.byref(status)),-2)
        self.assertEqual(status.value,99)
        publish(EyeDataV2());self.assertEqual(self.lib.Initial(2,None),0)
        self.assertEqual(self.lib.GetStatus(0,None),1004)
        self.assertEqual(self.lib.GetStatus(9,C.byref(status)),1)
        self.assertEqual(status.value,99)
        self.assertEqual(self.lib.GetStatus(0,C.byref(status)),0);self.assertEqual(status.value,2)
        self.assertEqual(self.lib.GetStatus(1,C.byref(status)),0);self.assertEqual(status.value,1)
        (Path(self.tmp.name)/'eye.frame').unlink()
        self.assertEqual(self.lib.GetStatus(0,C.byref(status)),0);self.assertEqual(status.value,0)

    def test_eye_roundtrip_preserves_validity(self):
        sample = EyeDataV2()
        sample.frame_sequence = 42
        sample.verbose.left.validity = (1 << 63) | 8
        sample.verbose.left.openness = .625
        publish(sample)
        self.assertEqual(self.lib.Initial(2, None), 0)
        result = EyeDataV2()
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(result)), 0)
        self.assertEqual(result.frame_sequence, 42)
        self.assertEqual(result.verbose.left.validity, (1 << 63) | 8)
        self.assertEqual(result.verbose.left.openness, .625)

    def test_legacy_eye_getter_uses_v2_measurements_without_overwriting_caller(self):
        self.assertEqual(C.sizeof(EyeData),216)
        self.assertEqual(EyeData.verbose.offset,16)
        result=EyeData()
        self.assertEqual(self.lib.GetEyeData(None),-2)
        self.assertEqual(self.lib.GetEyeData(C.byref(result)),-2)
        sample=EyeDataV2();sample.no_user=1;sample.frame_sequence=42;sample.timestamp=123
        sample.verbose.left.validity=31;sample.verbose.left.openness=.75
        sample.left_expression.wide=.8
        publish(sample);self.assertEqual(self.lib.Initial(0,None),0)
        self.assertEqual(self.lib.GetEyeData(None),1004)
        self.assertEqual(self.lib.GetEyeData(C.byref(result)),0)
        self.assertEqual((result.no_user,result.frame_sequence,result.timestamp),(1,42,123))
        self.assertEqual(result.verbose.left.validity,31)
        self.assertEqual(result.verbose.left.openness,.75)
        (Path(self.tmp.name)/'eye.frame').unlink()
        before=bytes(result)
        self.assertEqual(self.lib.GetEyeData(C.byref(result)),13)
        self.assertEqual(bytes(result),before)

    def test_measurement_only_polling_preserves_prediction_fields_and_returns_camera_data(self):
        frame = EyeDataV2(frame_sequence=77, timestamp=31)
        frame.verbose.left.validity = 5
        frame.verbose.left.pupil_diameter_mm = 4.25
        frame.verbose.right.direction.x = -.375
        publish(frame, eye_aux=bytes(frame.verbose))
        self.assertEqual(self.lib.Initial(0, None), 0)
        self.assertEqual(self.lib.Initial(2, None), 0)
        legacy, modern = EyeData(), EyeDataV2()
        for data, getter in ((legacy, self.lib.GetEyeData), (modern, self.lib.GetEyeData_v2)):
            C.memset(C.byref(data), 0xa5, C.sizeof(data))
            data.no_user = 1
            if isinstance(data, EyeDataV2):
                data.left_expression.wide, data.right_expression.squeeze = .75, .25
            expected = type(data).from_buffer_copy(data)
            expected.frame_sequence, expected.timestamp = frame.frame_sequence, frame.timestamp
            expected.verbose = frame.verbose
            self.assertEqual(getter(C.byref(data)), 0)
            self.assertEqual(bytes(data), bytes(expected))

        image = (C.c_ubyte * 20000).from_buffer_copy(b'X' * 20000)
        has_image, has_expression = C.c_int32(-1), C.c_int32(-1)
        modern.frame_sequence, modern.timestamp = 1, 2
        modern.verbose = Verbose()
        self.assertEqual(self.lib.SRanipalLinux_GetEyeFrameCapabilities(
            C.byref(modern), image, len(image), C.byref(has_image), C.byref(has_expression)), 0)
        self.assertEqual(bytes(modern), bytes(frame))  # The Linux snapshot extension returns the raw frame.
        self.assertEqual((has_image.value, has_expression.value), (0, 0))

        legacy.frame_sequence, legacy.timestamp = -2, -3
        legacy.verbose = Verbose()
        expected = EyeData.from_buffer_copy(legacy)
        expected.verbose = frame.verbose
        values = (C.c_float * 6)(*([.625] * 6))
        ip, vp = C.c_void_p(C.addressof(image)), C.c_void_p(C.addressof(values))
        self.assertEqual(self.lib.GetEyeDataAndImage(C.byref(legacy), C.byref(ip), C.byref(vp)), 13)
        self.assertEqual(bytes(legacy), bytes(expected))
        self.assertEqual(bytes(image), b'X' * 20000)
        self.assertEqual(list(values), [.625] * 6)

    def test_legacy_and_v2_eye_initialization_are_independent(self):
        publish(EyeDataV2())
        self.assertEqual(self.lib.Initial(0,None),0)
        self.assertEqual(self.lib.GetEyeData(C.byref(EyeData())),0)
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(EyeDataV2())),-2)
        self.assertEqual(self.lib.Initial(2,None),0)
        self.assertEqual(self.lib.GetEyeData_v2(None),1004)
        self.lib.Release(0)
        self.assertEqual(self.lib.GetEyeData(C.byref(EyeData())),-2)
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(EyeDataV2())),0)

    def test_system_clock_uses_low_40_bits_of_linux_monotonic_microseconds(self):
        value=C.c_int64(-1)
        self.assertEqual(self.lib.SRanipal_GetSystemTime(None),1004)
        self.assertEqual(self.lib.SRanipal_GetSystemTime(C.byref(value)),-2)
        self.assertEqual(value.value,0)
        publish(EyeDataV2())
        self.assertEqual(self.lib.Initial(2,None),0)
        before=(time.monotonic_ns()//1000)&((1<<40)-1)
        self.assertEqual(self.lib.SRanipal_GetSystemTime(C.byref(value)),0)
        after=(time.monotonic_ns()//1000)&((1<<40)-1)
        self.assertLessEqual((value.value-before)&((1<<40)-1),(after-before)&((1<<40)-1))

    def test_version_reports_linux_implementation_without_initialization(self):
        value=C.c_char_p()
        self.assertEqual(self.lib.SRanipal_GetVersion(None),1004)
        self.assertEqual(self.lib.SRanipal_GetVersion(C.byref(value)),0)
        self.assertEqual(value.value,b'0.1.0-linux')

    def test_lip_roundtrip_does_not_overwrite_pointer(self):
        sample = LipWire()
        sample.frame = 101
        sample.weights[59] = .75
        publish(sample)
        self.assertEqual(self.lib.Initial(3, None), 0)
        result = LipDataV2()
        result.image = 1234
        self.assertEqual(self.lib.GetLipData_v2(C.byref(result)), 0)
        self.assertEqual(result.image, 1234)
        self.assertEqual(result.weights[59], .75)

    def test_lip_null_pointer_error_follows_initialization_check(self):
        self.assertEqual(self.lib.GetLipData(None),-2)
        self.assertEqual(self.lib.GetLipData_v2(None),-2)
        publish(LipWireV1());publish(LipWire())
        self.assertEqual(self.lib.Initial(1,None),0)
        self.assertEqual(self.lib.GetLipData(None),1004)
        self.assertEqual(self.lib.GetLipData_v2(None),-2)
        self.assertEqual(self.lib.Initial(3,None),0)
        self.assertEqual(self.lib.GetLipData_v2(None),1004)

    def test_legacy_lip_uses_own_27_value_transport(self):
        self.assertEqual(LegacyLipData.weights.offset,16)
        result=LegacyLipData();result.image=1234
        self.assertEqual(self.lib.GetLipData(C.byref(result)),-2)
        sample=LipWireV1();sample.frame=7;sample.time=8;sample.weights[26]=.75
        publish(sample);self.assertEqual(self.lib.Initial(1,None),0)
        self.assertEqual(self.lib.GetLipData(C.byref(result)),0)
        self.assertEqual((result.frame,result.time,result.image,result.weights[26]),(7,8,1234,.75))
        (Path(self.tmp.name)/'lip-v1.frame').unlink()
        before=bytes(result)
        self.assertEqual(self.lib.GetLipData(C.byref(result)),13)
        self.assertEqual(bytes(result),before)

    def test_stale_future_malformed_and_symlink_rejected(self):
        sample = EyeDataV2()
        publish(sample)
        path = Path(self.tmp.name) / "eye.frame"
        good = path.read_bytes()
        for timestamp in (time.monotonic_ns()-1_000_000_000, time.monotonic_ns()+10_000_000_000):
            path.write_bytes(good[:16] + struct.pack("<Q", timestamp) + good[24:])
            self.assertEqual(self.lib.Initial(2, None), 1023)
        path.write_bytes(b"wrong")
        self.assertEqual(self.lib.Initial(2, None), 1023)
        path.unlink()
        target = Path(self.tmp.name) / "target"
        target.write_bytes(good)
        path.symlink_to(target)
        self.assertEqual(self.lib.Initial(2, None), 1023)

    def test_disconnection_returns_data_not_found(self):
        publish(EyeDataV2())
        self.assertEqual(self.lib.Initial(2, None), 0)
        (Path(self.tmp.name) / "eye.frame").unlink()
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(EyeDataV2())), 13)

    def _raw_publish(self, sample, kind):
        payload=bytes(sample)
        packet=struct.pack("<8sIIQ",b"SRLINUX1",kind,len(payload),time.monotonic_ns())+payload
        (Path(self.tmp.name)/("eye.frame" if kind==2 else "lip.frame")).write_bytes(packet)

    def test_invalid_eye_payload_rejected_in_python_and_native(self):
        setters = [
            lambda e:setattr(e,"no_user",2),
            lambda e:setattr(e.verbose.combined,"convergence_valid",255),
            lambda e:setattr(e.verbose.improvements,"count",-1),
            lambda e:setattr(e.verbose.improvements,"count",11),
            lambda e:setattr(e.verbose.left.origin_mm,"x",float("nan")),
            lambda e:setattr(e.verbose.right.direction,"z",float("inf")),
            lambda e:setattr(e.verbose.combined.eye,"pupil_diameter_mm",float("-inf")),
            lambda e:setattr(e.verbose.left.pupil_position,"y",float("nan")),
            lambda e:setattr(e.verbose.combined,"convergence_mm",float("nan")),
            lambda e:setattr(e.right_expression,"squeeze",float("nan")),
        ]
        for index,change in enumerate(setters):
            with self.subTest(field=index):
                valid=EyeDataV2();publish(valid)
                self.assertEqual(self.lib.Initial(2,None),0)
                sample=EyeDataV2();change(sample)
                with self.assertRaises(ValueError):publish(sample)
                self._raw_publish(sample,2)
                result=EyeDataV2();result.frame_sequence=123456
                before=bytes(result)
                self.assertEqual(self.lib.GetEyeData_v2(C.byref(result)),13)
                self.assertEqual(bytes(result),before)
                self.assertEqual(self.lib.IsViveProEye(),0)
                self.assertEqual(self.lib.Initial(2,None),1023)

    def test_nonfinite_lip_payload_rejected_and_output_unchanged(self):
        for value in [float("nan"),float("inf"),float("-inf")]:
            with self.subTest(value=value):
                publish(LipWire());self.assertEqual(self.lib.Initial(3,None),0)
                sample=LipWire();sample.weights[59]=value
                with self.assertRaises(ValueError):publish(sample)
                self._raw_publish(sample,3)
                result=LipDataV2();result.frame=8765;result.image=1234
                before=bytes(result)
                self.assertEqual(self.lib.GetLipData_v2(C.byref(result)),13)
                self.assertEqual(bytes(result),before)
                self.assertEqual(self.lib.Initial(3,None),1023)

    def test_non_x86_host_rejected_by_publisher(self):
        with patch("sranipal_linux.frames.platform.machine",return_value="aarch64"):
            with self.assertRaises(RuntimeError):publish(EyeDataV2())

if __name__ == "__main__":
    unittest.main()
