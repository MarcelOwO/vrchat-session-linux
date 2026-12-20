import unittest
import numpy as np
from sranipal_linux.lip_capture import FacialCapture,FacialCaptureError
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux.lip_tracker import LipTracker

class Camera:
    def __init__(self):self.values={};self.released=False;self.frame=np.zeros((400,400,2),dtype=np.uint8)
    def isOpened(self):return True
    def set(self,prop,value):self.values[prop]=value;return True
    def get(self,prop):return self.values[prop]
    def read(self):return True,self.frame
    def release(self):self.released=True
class Backend:
    CAP_V4L2=1;CAP_PROP_CONVERT_RGB=2;CAP_PROP_FOURCC=3;CAP_PROP_FRAME_WIDTH=4;CAP_PROP_FRAME_HEIGHT=5
    def __init__(self):self.camera=Camera()
    def VideoCapture(self,node,api):return self.camera
    def VideoWriter_fourcc(self,*chars):return 1234

class LipCaptureTests(unittest.TestCase):
    def candidate(self):return FacialCameraCandidate('/dev/video1','0bb4:0321','HTC Multimedia Camera',0,'/sys/mock')
    def test_raw_bytes_are_preserved_and_copied(self):
        backend=Backend();backend.camera.frame[0,0]=[17,203]
        with FacialCapture(self.candidate(),backend=backend,clock=lambda:123) as capture:
            frame=capture.read()
            self.assertEqual((frame.sequence,frame.host_monotonic_ns),(0,123))
            self.assertEqual(list(frame.array()[0,:2]),[17,203])
            backend.camera.frame[0,0]=0
            self.assertEqual(list(frame.array()[0,:2]),[17,203])
        self.assertTrue(backend.camera.released)
    def test_backend_rate_is_observed_without_a_capture_setting(self):
        backend=Backend()
        backend.CAP_PROP_FPS=6
        with FacialCapture(self.candidate(),backend=backend) as capture:
            self.assertNotIn(6,backend.camera.values)
            backend.camera.values[6]=60.
            self.assertEqual(capture.reported_fps(),60.)
            backend.camera.values[6]=float("nan")
            self.assertIsNone(capture.reported_fps())

    def test_invalid_format_releases_device(self):
        backend=Backend();backend.camera.get=lambda prop:0
        with self.assertRaises(FacialCaptureError):FacialCapture(self.candidate(),backend=backend)
        self.assertTrue(backend.camera.released)
    def test_converted_color_frame_is_rejected(self):
        backend=Backend();backend.camera.frame=np.zeros((400,400,3),dtype=np.uint8)
        with FacialCapture(self.candidate(),backend=backend) as capture:
            with self.assertRaises(FacialCaptureError):capture.read()
    def test_mock_capture_reaches_model_without_device_io(self):
        backend=Backend()
        with FacialCapture(self.candidate(),backend=backend,clock=lambda:123) as capture:
            output=LipTracker().process_capture(capture.read(),swap_halves=True,frame_sequence=4,timestamp_ms=9)
        self.assertEqual((output.frame,output.time),(4,9))

    def test_backend_configuration_exception_releases_camera_and_retains_cause(self):
        from unittest.mock import Mock
        backend = Backend()
        backend.error = type('OpenCVError', (Exception,), {})
        error = backend.error('format negotiation failed')
        backend.camera.set = Mock(side_effect=error)
        with self.assertRaises(FacialCaptureError) as caught:
            FacialCapture(self.candidate(), backend=backend)
        self.assertIs(caught.exception.__cause__, error)
        self.assertTrue(backend.camera.released)
