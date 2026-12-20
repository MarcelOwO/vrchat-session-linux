import ctypes as C
import struct
import tempfile
import unittest
from pathlib import Path
import numpy as np
from sranipal_linux.frames import LipWireV1,publish
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
from sranipal_linux.lip_tracker import LipTrackerV1,LipTracker,LipTrackerDual
from unittest.mock import patch

class LegacyLipTests(unittest.TestCase):
    def test_dual_tracker_matches_independent_pipelines_and_runs_one_inference(self):
        class Model:
            def __init__(self):self.calls=0;self.raw=np.zeros((1,30),dtype=np.float32)
            def run(self,_):self.calls+=1;return [self.raw]
        dual=LipTrackerDual();legacy=LipTrackerV1();modern=LipTracker()
        dual.model=Model();legacy.model=Model();modern.model=Model()
        rng=np.random.default_rng(42)
        with patch('sranipal_linux.lip_tracker.preprocess_image',return_value=None):
            for index in range(80):
                raw=rng.random((1,30),dtype=np.float32);raw[0,0]=1 if index<50 else 0
                dual.model.raw=legacy.model.raw=modern.model.raw=raw
                old,new=dual.process_image(None,frame_sequence=index,timestamp_ms=10)
                expected_old=legacy.process_image(None,frame_sequence=index,timestamp_ms=10)
                expected_new=modern.process_image(None,frame_sequence=index,timestamp_ms=10)
                self.assertEqual(bytes(old),bytes(expected_old));self.assertEqual(bytes(new),bytes(expected_new))
        self.assertEqual(dual.model.calls,80)

    def test_dual_postprocessing_failure_restores_both_histories(self):
        dual=LipTrackerDual()
        class Model:
            def run(self,_):return [np.ones((1,30),dtype=np.float32)]
        dual.model=Model();before=(bytes(dual.legacy_postprocessor.memory),bytes(dual.postprocessor.memory))
        with patch('sranipal_linux.lip_tracker.preprocess_image',return_value=None),patch.object(dual.postprocessor,'step',side_effect=ValueError('failure')):
            with self.assertRaises(ValueError):dual.process_image(None,frame_sequence=1,timestamp_ms=2)
        self.assertEqual((bytes(dual.legacy_postprocessor.memory),bytes(dual.postprocessor.memory)),before)

    def test_presence_gate_and_private_overflow_slot(self):
        post=LipPostprocessorV1();raw=np.full(30,.5,dtype=np.float32);raw[0]=1
        for _ in range(27):result=post.step(raw)
        self.assertEqual(result.shape,(27,));self.assertEqual(post.output.shape,(28,))
        self.assertEqual(post.output[27],1)
        self.assertEqual(result[26],raw[24])
        for _ in range(28):result=post.step(np.zeros(30,dtype=np.float32))
        self.assertTrue(np.all(result==0))
        with self.assertRaises(ValueError):post.step(np.zeros(29,dtype=np.float32))

    def test_real_model_reaches_legacy_transport(self):
        tracker=LipTrackerV1()
        frame=tracker.process_image(np.zeros((400,800),dtype=np.uint8),frame_sequence=12,timestamp_ms=34)
        self.assertIsInstance(frame,LipWireV1);self.assertEqual(C.sizeof(frame),116)
        with tempfile.TemporaryDirectory() as directory:
            publish(frame,directory)
            data=(Path(directory)/'lip-v1.frame').read_bytes()
            magic,kind,length,_=struct.unpack_from('<8sIIQ',data)
            self.assertEqual((magic,kind,length),(b'SRLINUX1',4,116))
            self.assertEqual(data[24:],bytes(frame))
