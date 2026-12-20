"""Verify externally installed model selection in a separate working directory."""
import os
from pathlib import Path
import tempfile
import unittest
import numpy as np
from sranipal_linux.model_assets import asset_root
from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.lip_tracker import LipTracker

@unittest.skipUnless((asset_root()/'model').is_dir(), 'See MODELS.md for private model setup')
class LocalModelTests(unittest.TestCase):
    def test_default_pipelines_from_unrelated_working_directory(self):
        try:import cv2
        except ImportError:self.skipTest('optional image dependency absent')
        old=Path.cwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.chdir(tmp)
                eye=EyeTracker().process_image(np.zeros((100,200),dtype=np.uint8),
                    frame_sequence=1,timestamp_ms=0,left_origin_valid=False,right_origin_valid=False)
                lip=LipTracker().process_image(np.zeros((400,800),dtype=np.uint8),
                    frame_sequence=1,timestamp_ms=0)
                self.assertEqual((len(eye.raw),len(eye.processed),len(lip.weights)),(5,30,60))
        finally:
            os.chdir(old)
