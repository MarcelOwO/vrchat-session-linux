import tempfile
import threading
import unittest
from pathlib import Path
from sranipal_linux.lip_capture import FacialFrame
from sranipal_linux.eye_diagnostics import read_status
from sranipal_linux.lip_runtime import FacialRuntime

class Capture:
    def __init__(self):
        self.entered=threading.Event();self.release=threading.Event();self.closed=False;self.timestamp=1_000_000;self.pixels=bytes(320000)
    def read(self):
        self.entered.set()
        if not self.release.wait(2):raise TimeoutError('test capture timed out')
        return FacialFrame(1,self.timestamp,self.pixels)
    def close(self):self.closed=True

class Tracker:
    def process_capture(self,*args,**kwargs):return object()

class FacialDiagnosticsTests(unittest.TestCase):
    def test_capture_to_output_time_ends_after_both_sdk_publications(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        capture = Capture()
        capture.release.set()
        published_at = []
        now = [10_000_000]
        capture.timestamp = now[0]
        tracker = Mock()
        def process(*args, **kwargs):
            now[0] += 9_000_000
            return ('legacy','modern')
        tracker.process_capture.side_effect = process
        tracker.last_presence_score = None
        def publish(frame):
            now[0] += 4_000_000
            published_at.append((frame,now[0]))
        runtime = FacialRuntime(capture,tracker,swap_halves=False,publisher=publish)
        runtime.camera_reported_fps = 60.
        runtime.diagnostics_server = Mock()
        with patch('sranipal_linux.lip_runtime.time', SimpleNamespace(monotonic_ns=lambda:now[0])):
            runtime.step_host_monotonic()
            self.assertEqual(runtime.processing_total_ns,9_000_000)
            self.assertEqual(runtime.capture_to_output_total_ns,17_000_000)
            self.assertEqual(runtime.last_frame_monotonic_ns,published_at[-1][1])
            self.assertEqual((runtime.capture_to_output_samples,runtime.over_frame_interval),(1,1))
            # A slower advertised rate gives the same publications a longer interval.
            runtime.camera_reported_fps = 30.
            capture.timestamp = now[0]
            runtime.step_host_monotonic()
            self.assertEqual((runtime.capture_to_output_samples,runtime.over_frame_interval),(2,1))
            # Unknown camera rate still permits timing the host path.
            runtime.camera_reported_fps = None
            capture.timestamp = now[0]
            runtime.step_host_monotonic()
            self.assertEqual((runtime.capture_to_output_samples,runtime.over_frame_interval),(3,1))
            capture.timestamp = now[0] + 100_000_000
            runtime.step_host_monotonic()
            self.assertEqual(runtime.capture_to_output_samples,3)
            self.assertEqual(runtime.capture_to_output_total_ns,51_000_000)
            self.assertEqual(runtime.frames_published,4)
            runtime.close()

    def test_snapshot_reports_completed_frames_and_keeps_unknown_camera_rate_distinct(self):
        import json
        from sranipal_linux.lip_diagnostics import FacialDiagnosticsServer
        with tempfile.TemporaryDirectory() as directory:
            server = FacialDiagnosticsServer(directory=directory)
            runtime = FacialRuntime(Capture(),Tracker(),swap_halves=False,publisher=lambda _:None)
            try:
                runtime.camera_reported_fps = 60.
                server.update(runtime)
                snapshot = json.loads(server._snapshot)
                self.assertEqual(snapshot['capture_to_output_samples'],0)
                self.assertIsNone(snapshot['mean_capture_to_output_ms'])
                self.assertIsNone(snapshot['captures_over_frame_interval'])
                runtime.capture_to_output_samples = 2
                runtime.capture_to_output_total_ns = 33_000_000
                runtime.over_frame_interval = 1
                server.update(runtime)
                snapshot = json.loads(server._snapshot)
                self.assertEqual(snapshot['mean_capture_to_output_ms'],16.5)
                self.assertEqual(snapshot['captures_over_frame_interval'],1)
                runtime.camera_reported_fps = None
                server.update(runtime)
                self.assertIsNone(json.loads(server._snapshot)['captures_over_frame_interval'])
            finally:
                runtime.close()
                server.close()

    def test_read_while_capture_blocks_and_after_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            capture=Capture();runtime=FacialRuntime(capture,Tracker(),swap_halves=False,publisher=lambda _:None)
            runtime.enable_diagnostics(directory=directory)
            errors=[]
            def step():
                try:runtime.step_host_monotonic()
                except Exception as error:errors.append(error)
            worker=threading.Thread(target=step);worker.start()
            try:
                self.assertTrue(capture.entered.wait(1))
                status=read_status(module='face',directory=directory)
                self.assertEqual(status['runtime_state'],'running')
                self.assertEqual(status['frames_published'],0)
                self.assertIsNone(status['mean_tracker_processing_ms'])
                self.assertIsNone(status['last_frame_monotonic_ns'])
                self.assertIsNone(status["host_capture_interval_ns"])
                capture.release.set();worker.join(2)
                self.assertFalse(worker.is_alive());self.assertFalse(errors)
                status=read_status(module='face',directory=directory)
                self.assertEqual(status['frames_published'],1)
                self.assertGreaterEqual(status['mean_tracker_processing_ms'],0.)
                self.assertIsNone(status['missing_driver_frames'])
                self.assertIsNone(status["camera_reported_fps"])
                self.assertIsNone(status["host_capture_interval_ns"])
                capture.timestamp+=17_000_000
                runtime.step_host_monotonic()
                self.assertEqual(read_status(module="face",directory=directory)["host_capture_interval_ns"],17_000_000)
                self.assertEqual(read_status(module='face',directory=directory)['pixel_changes'],0)
                capture.pixels = bytes([42])*320000
                runtime.step_host_monotonic()
                self.assertEqual(read_status(module='face',directory=directory)['pixel_changes'],1)
                self.assertIsInstance(status['last_frame_monotonic_ns'],int)
                self.assertLessEqual(status['last_frame_monotonic_ns'],status['snapshot_monotonic_ns'])
            finally:
                capture.release.set();worker.join(2);runtime.close()
            self.assertTrue(capture.closed)
            self.assertFalse((Path(directory)/'face-diagnostics.sock').exists())

    def test_failure_does_not_expose_exception_message(self):
        with tempfile.TemporaryDirectory() as directory:
            capture=Capture()
            def fail():raise OSError('private camera information')
            capture.read=fail
            runtime=FacialRuntime(capture,Tracker(),swap_halves=True,publisher=lambda _:None)
            runtime.enable_diagnostics(directory=directory)
            try:
                with self.assertRaises(OSError):runtime.step_host_monotonic()
                status=read_status(module='face',directory=directory)
                self.assertEqual(status['runtime_state'],'failed')
                self.assertEqual(status['error_type'],'OSError')
                self.assertNotIn('private camera information',str(status))
            finally:runtime.close()
