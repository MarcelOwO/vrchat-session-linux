import unittest
import ctypes as C
import os
import tempfile
from unittest.mock import patch
import numpy as np
from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_measurements import sample_from_htc_callback,verbose_from_wearable
from sranipal_linux.tobii_wearable import WearableField
from sranipal_linux.frames import EyeDataV2,publish
from sranipal_linux.eye_tracker import EyeTracker

class PipelineTests(unittest.TestCase):
    def test_status_controller_sends_after_projection_and_retries_known_failure(self):
        from sranipal_linux.eye_status import EyeStatusHistory,EyeStatusScheduler,EyeStatusController
        from sranipal_linux.eye_hid import build_tracking_status
        history=EyeStatusHistory.fresh_process();scheduler=EyeStatusScheduler(history)
        now=[1_000_000_001];reports=[];codes=iter((7,0))
        def send(report):reports.append(report);now[0]+=1;return next(codes)
        controller=EyeStatusController(scheduler,send,clock_ns=lambda:now[0])
        pipeline=EyePipeline(status_controller=controller)
        sample=sample_from_htc_callback(bytes(252));image=np.zeros((100,200),dtype=np.uint8)
        with patch('sranipal_linux.eye_pipeline.project_expressions',side_effect=ValueError('bad projection')):
            with self.assertRaises(ValueError):pipeline.process(image,sample,frame_sequence=1,timestamp_ms=1)
        self.assertEqual(reports,[])
        pipeline.process(image,sample,frame_sequence=1,timestamp_ms=1)
        self.assertEqual(scheduler.last_success_ns,0)
        pipeline.process(image,sample,frame_sequence=2,timestamp_ms=2)
        self.assertEqual(reports,[build_tracking_status(0)]*2)
        self.assertEqual(scheduler.last_success_ns,now[0])
        pipeline.process(image,sample,frame_sequence=3,timestamp_ms=3)
        self.assertEqual(len(reports),2)

    def test_uncertain_status_send_blocks_next_frame_before_inference(self):
        from sranipal_linux.eye_status import EyeStatusHistory,EyeStatusScheduler,EyeStatusController
        scheduler=EyeStatusScheduler(EyeStatusHistory.fresh_process())
        def send(report):raise OSError('unknown send outcome')
        pipeline=EyePipeline(status_controller=EyeStatusController(scheduler,send,clock_ns=lambda:2_000_000_000))
        sample=sample_from_htc_callback(bytes(252));image=np.zeros((100,200),dtype=np.uint8)
        with self.assertRaises(OSError):pipeline.process(image,sample,frame_sequence=1,timestamp_ms=1)
        state=bytes(pipeline.tracker.postprocessor.memory);history=scheduler.history.histories
        with self.assertRaisesRegex(RuntimeError,'unresolved'):
            pipeline.process(image,sample,frame_sequence=2,timestamp_ms=2)
        self.assertEqual(bytes(pipeline.tracker.postprocessor.memory),state)
        self.assertEqual(scheduler.history.histories,history)
    def test_wearable_measurements_reach_real_model_and_sdk_frame(self):
        values={1:123456,2:(1.,2.,3.),3:1,4:(.1,.2,.3),5:1,6:3.5,7:.5,
                8:(4.,5.,6.),9:1,10:(.4,.5,.6),11:1,12:3.,13:.7,
                16:(.2,.3),17:(.5,.4),18:(0.,0.,1.),19:1,
                20:(5.,6.,7.),21:1,26:0,27:0}
        measurement=verbose_from_wearable(tuple(WearableField(k,v) for k,v in values.items()))
        frame=EyePipeline().process(np.zeros((100,200),dtype=np.uint8),measurement,
                                    frame_sequence=7,timestamp_ms=12)
        self.assertEqual(frame.verbose.left.origin_mm.x,1.)
        self.assertEqual(frame.verbose.combined.eye.origin_mm.z,7.)
        self.assertEqual(frame.verbose.combined.eye.validity,3)
        self.assertEqual((frame.frame_sequence,frame.timestamp),(7,12))
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if library:
            native=C.CDLL(library)
            native.Initial.argtypes=[C.c_int32,C.c_void_p]
            native.GetEyeData_v2.argtypes=[C.POINTER(EyeDataV2)]
            with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
                publish(frame)
                self.assertEqual(native.Initial(2,None),0)
                received=EyeDataV2()
                try:
                    self.assertEqual(native.GetEyeData_v2(C.byref(received)),0)
                    self.assertEqual(bytes(received),bytes(frame))
                finally:native.Release(2)

    def test_real_model_produces_valid_sdk_frame_with_explicit_metadata(self):
        pipeline=EyePipeline()
        sample=sample_from_htc_callback(bytes(252))
        frame=pipeline.process(np.zeros((100,200),dtype=np.uint8),sample,frame_sequence=7,timestamp_ms=12)
        self.assertEqual((frame.frame_sequence,frame.timestamp),(7,12))
        self.assertEqual(frame.verbose.left.validity,0)
        self.assertEqual(frame.verbose.right.validity,0)

    def test_failed_projection_restores_expression_history(self):
        pipeline=EyePipeline()
        before=bytes(pipeline.tracker.postprocessor.memory)
        with patch('sranipal_linux.eye_pipeline.project_expressions',side_effect=ValueError('bad projection')):
            with self.assertRaises(ValueError):
                pipeline.process(np.zeros((100,200),dtype=np.uint8),sample_from_htc_callback(bytes(252)),frame_sequence=1,timestamp_ms=1)
        self.assertEqual(bytes(pipeline.tracker.postprocessor.memory),before)

    def test_optional_status_history_records_only_successful_projection(self):
        from sranipal_linux.eye_status import EyeStatusHistory
        status=EyeStatusHistory([0]*16,[0]*16,index=0);pipeline=EyePipeline(status_history=status)
        sample=sample_from_htc_callback(bytes(252));image=np.zeros((100,200),dtype=np.uint8)
        with patch('sranipal_linux.eye_pipeline.project_expressions',side_effect=ValueError('bad projection')):
            with self.assertRaises(ValueError):pipeline.process(image,sample,frame_sequence=1,timestamp_ms=1)
        self.assertEqual(status.index,0)
        pipeline.process(image,sample,frame_sequence=1,timestamp_ms=1)
        self.assertEqual(status.index,1)
        self.assertEqual((status.histories[0][1],status.histories[1][1]),(-1,-1))
