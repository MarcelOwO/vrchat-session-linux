import unittest
import numpy as np
from sranipal_linux.model_assets import asset_root
from sranipal_linux.eye_images import LimitedImagePair
from sranipal_linux.eye_measurements import sample_from_htc_callback
from sranipal_linux.eye_pipeline import EyePipeline

class LimitedImagesTests(unittest.TestCase):
    def test_callback_buffer_order_and_independent_output(self):
        image=LimitedImagePair(bytes([3])*10000,bytes([9])*10000).packed()
        self.assertEqual(image.shape,(100,200))
        self.assertTrue(np.all(image[:,:100]==3));self.assertTrue(np.all(image[:,100:]==9))
    def test_invalid_buffer_lengths_fail_before_processing(self):
        for left,right in ((bytes(9999),bytes(10000)),(bytes(10000),bytes(10001))):
            with self.assertRaises(ValueError):LimitedImagePair(left,right)
        with self.assertRaises(TypeError):LimitedImagePair(bytearray(10000),bytes(10000))
    @unittest.skipUnless((asset_root()/'model').is_dir(), 'See MODELS.md for private model setup')
    def test_packed_pair_reaches_local_eye_model(self):
        pair=LimitedImagePair(bytes(10000),bytes(10000))
        result=EyePipeline().process(pair.packed(),sample_from_htc_callback(bytes(252)),frame_sequence=3,timestamp_ms=7)
        self.assertEqual((result.frame_sequence,result.timestamp),(3,7))
