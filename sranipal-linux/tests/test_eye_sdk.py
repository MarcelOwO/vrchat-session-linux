import ctypes as C
import os
import tempfile
import unittest
from unittest.mock import patch
from dataclasses import replace
from sranipal_linux.eye_sdk import project_expressions
from sranipal_linux.eye_tracker import EyeExpressionResult
from sranipal_linux.frames import EyeDataV2, publish

class EyeSDKTests(unittest.TestCase):
    def sample(self):
        frame=EyeDataV2()
        frame.frame_sequence=7
        frame.timestamp=42
        frame.verbose.left.validity=3
        frame.verbose.left.direction.z=1
        frame.verbose.left.pupil_diameter_mm=3.2
        frame.verbose.right.origin_mm.x=12
        result=EyeExpressionResult(7,42,True,False,(0,)*5,tuple(i/30 for i in range(30)))
        return result,frame

    def test_preserves_measurements_and_does_not_mutate_caller(self):
        result,frame=self.sample()
        before=bytes(frame)
        projected=project_expressions(result,frame)
        self.assertEqual(bytes(frame),before)
        for eye in ('left','right','combined'):
            a=getattr(frame.verbose,eye)
            b=getattr(projected.verbose,eye)
            if eye=='combined':
                self.assertEqual(bytes(a),bytes(b))
            else:
                self.assertEqual(a.validity,b.validity)
                self.assertEqual(bytes(a.origin_mm),bytes(b.origin_mm))
                self.assertEqual(bytes(a.direction),bytes(b.direction))
                self.assertEqual(a.pupil_diameter_mm,b.pupil_diameter_mm)
                self.assertEqual(bytes(a.pupil_position),bytes(b.pupil_position))

    def test_rejects_unsynchronized_or_invalid_results(self):
        result,frame=self.sample()
        for bad in (replace(result,timestamp_ms=43),replace(result,left_origin_valid=False),
                    replace(result,processed=(0,)*29),replace(result,processed=(float('nan'),)*30)):
            with self.assertRaises(ValueError):project_expressions(bad,frame)

    def test_projected_frame_reaches_native_getter(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library)
        native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.GetEyeData_v2.argtypes=[C.POINTER(EyeDataV2)]
        result,measured=self.sample()
        frame=project_expressions(result,measured)
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':tmp}):
            publish(frame)
            self.assertEqual(native.Initial(2,None),0)
            received=EyeDataV2()
            self.assertEqual(native.GetEyeData_v2(C.byref(received)),0)
            self.assertEqual(bytes(received),bytes(frame))
            native.Release(2)
