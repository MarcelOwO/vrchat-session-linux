"""Image-to-expression boundary checks; never claim live camera validation."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
from sranipal_linux.model_assets import asset_root
from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.eye_postprocess import EyePostprocessor

class EyeTrackerTests(unittest.TestCase):
    def test_bad_network_data_or_validity_does_not_advance_state(self):
        processor=EyePostprocessor()
        initial=bytes(processor.memory)
        for raw,left,right in (([1]*4,False,False),([float('nan')]*5,False,False),
                               ([-1]*5,False,False),([1]*5,1,False)):
            with self.assertRaises(ValueError):
                processor.step(raw,left_origin_valid=left,right_origin_valid=right)
            self.assertEqual(bytes(processor.memory),initial)

    def test_separate_streams_and_returned_arrays_do_not_share_state(self):
        first,second=EyePostprocessor(),EyePostprocessor()
        initial=bytes(second.memory)
        output=first.step([1]*5,left_origin_valid=False,right_origin_valid=False)
        snapshot=bytes(first.memory)
        output[:]=99
        self.assertEqual(bytes(first.memory),snapshot)
        self.assertEqual(bytes(second.memory),initial)
        self.assertNotEqual(bytes(first.memory),initial)

    def test_wrong_model_identity_fails_before_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'model/EyePrediction'
            root.mkdir(parents=True)
            (root/'00-0000.params_opencl.json').write_text('{}')
            with patch('sranipal_linux.eye_tracker.LegacyModel') as model:
                with self.assertRaises(ValueError):EyeTracker(tmp)
                model.assert_not_called()

    def test_failed_processing_restores_history_for_direct_tracker_use(self):
        tracker=EyeTracker.__new__(EyeTracker)
        tracker.postprocessor=EyePostprocessor()
        class Model:
            def run(self,_):return [np.ones((1,5),dtype=np.float32)]
        tracker.model=Model()
        initial=bytes(tracker.postprocessor.memory)
        def failure(*_,**__):
            tracker.postprocessor.memory[0]=123
            raise ArithmeticError('simulated numerical failure')
        def nonfinite(*_,**__):
            tracker.postprocessor.memory[0]=123
            return np.full(30,np.nan,dtype=np.float32)
        with patch('sranipal_linux.eye_tracker.preprocess_image',return_value=None):
            for effect,error in ((failure,ArithmeticError),(nonfinite,ValueError)):
                with patch.object(tracker.postprocessor,'step',side_effect=effect):
                    with self.assertRaises(error):
                        tracker.process_image(None,frame_sequence=1,timestamp_ms=2,
                                              left_origin_valid=False,right_origin_valid=False)
                self.assertEqual(bytes(tracker.postprocessor.memory),initial)

    def test_original_eye_model_packed_blank_image(self):
        root=asset_root(os.environ.get("SRANIPAL_ASSET_DIR"))
        if not (root/'model/EyePrediction/00-0000.params_opencl.params').exists():
            self.skipTest('private original eye model assets absent')
        try:import cv2
        except ImportError:self.skipTest('optional image preprocessing dependency absent')
        tracker=EyeTracker(root)
        image=np.zeros((100,200),dtype=np.uint8)
        result=tracker.process_image(image,frame_sequence=7,timestamp_ms=42,
                                     left_origin_valid=False,right_origin_valid=False)
        self.assertEqual((result.frame_sequence,result.timestamp_ms),(7,42))
        self.assertEqual(len(result.raw),5)
        self.assertEqual(result.processed,(0.0,)*30)
        initial=bytes(tracker.postprocessor.memory)
        with self.assertRaises(ValueError):
            tracker.process_image(image,frame_sequence=True,timestamp_ms=42,
                                  left_origin_valid=False,right_origin_valid=False)
        self.assertEqual(bytes(tracker.postprocessor.memory),initial)

if __name__=='__main__':unittest.main()
