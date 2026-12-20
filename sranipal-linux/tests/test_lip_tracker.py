"""Packed-frame and ABI integration tests, using synthetic images/values."""
import ctypes as C
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
from sranipal_linux.model_assets import asset_root
from sranipal_linux.frames import LipDataV2,publish
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.lip_tracker import LipTracker,LipTrackerV1,sdk_lip_frame

class LipTrackerTests(unittest.TestCase):
    def test_sdk_mapping_preserves_all_values_and_metadata(self):
        values=np.linspace(0,1,60,dtype=np.float32)
        frame=sdk_lip_frame(values,123,-2147483648)
        self.assertEqual(frame.frame,123)
        self.assertEqual(frame.time,-2147483648)
        np.testing.assert_array_equal(np.ctypeslib.as_array(frame.weights),values)

    def test_reject_invalid_metadata_and_weights(self):
        for sequence,timestamp in ((True,0),(2**31,0),(0,2**31),(0,1.5)):
            with self.assertRaises(ValueError):sdk_lip_frame(np.zeros(60),sequence,timestamp)
        for weights in (np.zeros(59),np.full(60,np.nan)):
            with self.assertRaises(ValueError):sdk_lip_frame(weights,0,0)

    def test_wrong_model_identity_fails_before_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"model/LPrediction";root.mkdir(parents=True)
            (root/"lip_opencl.json").write_text("{}")
            with patch("sranipal_linux.lip_tracker.LegacyModel") as model:
                with self.assertRaises(ValueError):LipTracker(tmp)
                model.assert_not_called()

    def test_single_version_failure_restores_memory_and_output(self):
        from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
        class Model:
            def run(self,_):return [np.ones((1,30),dtype=np.float32)]
        for tracker_type,processor_type in ((LipTracker,LipPostprocessor),(LipTrackerV1,LipPostprocessorV1)):
            for failure in ('exception','nonfinite'):
                with self.subTest(tracker=tracker_type.__name__,failure=failure):
                    tracker=tracker_type.__new__(tracker_type)
                    tracker.model=Model();tracker.postprocessor=processor_type()
                    processor=tracker.postprocessor
                    memory,output=bytes(processor.memory),processor.output.copy()
                    def broken(_):
                        processor.memory[0x118]=99;processor.output.fill(7)
                        if failure=='exception':raise RuntimeError('postprocessing failed')
                        return np.full(27 if tracker_type is LipTrackerV1 else 60,np.nan,dtype=np.float32)
                    with patch('sranipal_linux.lip_tracker.preprocess_image',return_value=None),patch.object(processor,'step',side_effect=broken):
                        with self.assertRaises((ValueError,RuntimeError)):
                            tracker.process_image(None,frame_sequence=1,timestamp_ms=2)
                    self.assertEqual(bytes(processor.memory),memory)
                    np.testing.assert_array_equal(processor.output,output)
                    with patch('sranipal_linux.lip_tracker.preprocess_image',return_value=None):
                        tracker.process_image(None,frame_sequence=2,timestamp_ms=3)

    def test_original_model_packed_blank_image_pipeline(self):
        root=asset_root(os.environ.get("SRANIPAL_ASSET_DIR"))
        if not (root/"model/LPrediction/lip_opencl.params").exists():self.skipTest("private model assets absent")
        try:import cv2
        except ImportError:self.skipTest("optional image preprocessing dependency absent")
        tracker=LipTracker(root)
        image=np.zeros((400,800),dtype=np.uint8)
        frame=tracker.process_image(image,frame_sequence=4,timestamp_ms=17)
        self.assertEqual((frame.frame,frame.time),(4,17))
        self.assertFalse(np.any(np.ctypeslib.as_array(frame.weights)))

    def test_postprocessed_pose_reaches_native_sdk_getter(self):
        library=os.environ.get("SRANIPAL_TEST_LIBRARY")
        if not library:self.skipTest("native SDK test library not selected")
        native=C.CDLL(library)
        native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.GetLipData_v2.argtypes=[C.POINTER(LipDataV2)]
        processor=LipPostprocessor()
        raw=np.zeros(30,dtype=np.float32);raw[[0,1,2,3,5,6]]=[1,.5,.5,.25,.5,.5]
        for _ in range(26):weights=processor.step(raw)
        self.assertGreater(weights[3],0)
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"SRANIPAL_LINUX_FRAME_DIR":tmp}):
            publish(sdk_lip_frame(weights,26,217))
            self.assertEqual(native.Initial(3,None),0)
            result=LipDataV2()
            self.assertEqual(native.GetLipData_v2(C.byref(result)),0)
            self.assertEqual((result.frame,result.time),(26,217))
            np.testing.assert_array_equal(np.ctypeslib.as_array(result.weights),weights)
            native.Release(3)

if __name__=="__main__":unittest.main()
