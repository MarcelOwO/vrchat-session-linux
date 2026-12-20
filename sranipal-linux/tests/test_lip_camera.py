import unittest
import numpy as np
from sranipal_linux.model_assets import asset_root
from sranipal_linux.lip_camera import pack_camera_frame,packing_mode_from_command_buffer,build_camera_mode_request,packing_mode_from_query_response
from sranipal_linux.lip_tracker import LipTracker

class LipCameraTests(unittest.TestCase):
    def test_mode_query_builds_source_header_and_zero_filled_tail(self):
        report=build_camera_mode_request(64)
        self.assertEqual(report[:13],bytes.fromhex('51 a2 60 04 01 80 18 11 14 90 01 00 01'))
        self.assertEqual(report[13:],bytes(51))
        for invalid in (16,65537,True,None):
            with self.assertRaises(ValueError):build_camera_mode_request(invalid)
    def test_mode_response_uses_byte_after_source_envelope(self):
        reply=bytearray(64);reply[0]=0x56
        self.assertFalse(packing_mode_from_query_response(bytes(reply)))
        reply[17]=255;self.assertTrue(packing_mode_from_query_response(bytes(reply)))
        for invalid in (bytes(17),bytes(64),None,bytearray(64)):
            with self.assertRaises(ValueError):packing_mode_from_query_response(invalid)
    def test_original_camera_command_selects_packing_mode(self):
        payload=bytearray(64);payload[3]=1
        self.assertFalse(packing_mode_from_command_buffer(bytes(payload)))
        payload[8]=255;self.assertTrue(packing_mode_from_command_buffer(bytes(payload)))
        for command in (0,2,255):
            payload[3]=command
            self.assertFalse(packing_mode_from_command_buffer(bytes(payload)))
        for invalid in (b'',bytes(63),bytes(65),None,bytearray(64)):
            with self.assertRaises(ValueError):packing_mode_from_command_buffer(invalid)
    def test_packing_modes_preserve_and_reverse_camera_halves(self):
        image=np.zeros((400,800),dtype=np.uint8)
        image[:,:400]=17;image[:,400:]=203
        direct=pack_camera_frame(image,swap_halves=False)
        reversed_frame=pack_camera_frame(image,swap_halves=True)
        self.assertTrue(np.all(direct[:,:400]==17));self.assertTrue(np.all(direct[:,400:]==203))
        self.assertTrue(np.all(reversed_frame[:,:400]==203));self.assertTrue(np.all(reversed_frame[:,400:]==17))
        reversed_frame[0,0]=0;self.assertEqual(image[0,400],203)
    def test_invalid_shapes_and_implicit_modes_are_rejected(self):
        for image in (np.zeros((400,800,3),dtype=np.uint8),np.zeros((400,799),dtype=np.uint8),np.zeros((400,800),dtype=np.float32)):
            with self.assertRaises(ValueError):pack_camera_frame(image,swap_halves=True)
        with self.assertRaises(ValueError):pack_camera_frame(np.zeros((400,800),dtype=np.uint8),swap_halves=1)
    @unittest.skipUnless((asset_root()/'model').is_dir(), 'See MODELS.md for private model setup')
    def test_camera_frame_reaches_local_lip_model(self):
        frame=LipTracker().process_camera_image(np.zeros((400,800),dtype=np.uint8),swap_halves=True,frame_sequence=4,timestamp_ms=17)
        self.assertEqual((frame.frame,frame.time),(4,17))
