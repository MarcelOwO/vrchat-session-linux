"""Repeated camera pixels reuse only the stateless, unchanged shipped CNN."""
import cProfile
import struct
import unittest
from unittest.mock import Mock

import numpy as np

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.frames import Verbose
from sranipal_linux.legacy_tvm import FormatError,LegacyModel


def model_calls(action):
    """Count real evaluator executions without replacing the evaluated method."""
    profile=cProfile.Profile()
    result=profile.runcall(action)
    calls=sum(entry.callcount for entry in profile.getstats()
              if entry.code is LegacyModel.run.__code__)
    return result,calls


class EyeInferenceCacheTests(unittest.TestCase):
    def test_cached_and_uncached_frames_and_history_match_through_stream_changes(self):
        cached,reference=EyeTracker(),EyeTracker()
        reference._can_cache_inference=lambda:False
        pipelines=EyePipeline(tracker=cached),EyePipeline(tracker=reference)
        image=np.random.default_rng(41).integers(0,256,(100,200),dtype=np.uint8)
        states=[]
        ready_frames=[]

        def sequence():
            for index in range(64):
                if index==40:image[20:80,30:170]=127
                if index==62:cached.model=reference.model
                verbose=Verbose()
                verbose.left.validity=9 if index<48 or index%3 else 8
                verbose.right.validity=9 if index<48 or index%4 else 8
                verbose.left.openness=.2
                verbose.right.openness=.8
                sample=HtcCallbackSample(index,index*8,bytes(verbose))
                outcomes=[pipeline.process_with_result(image,sample,frame_sequence=index,
                                                       timestamp_ms=index*8)
                          for pipeline in pipelines]
                self.assertEqual(bytes(outcomes[0][0]),bytes(outcomes[1][0]),f'frame {index}')
                self.assertEqual(outcomes[0][1].raw,outcomes[1][1].raw,f'raw frame {index}')
                self.assertEqual(outcomes[0][1].processed,outcomes[1][1].processed,
                                 f'processed frame {index}')
                self.assertEqual(len(cached.postprocessor.memory),864)
                self.assertEqual(cached.postprocessor.memory,reference.postprocessor.memory)
                states.append(bytes(cached.postprocessor.memory))
                presence_count=struct.unpack_from('<I',states[-1],8)[0]
                if presence_count>20:
                    ready_frames.append(index)
                if index==31:
                    self.assertEqual(presence_count,32)
                    # The expression stage increments offset 0xc only after
                    # the original source's 21-frame presence gate opens.
                    self.assertGreater(struct.unpack_from('<I',states[-1],0xc)[0],0)
                    self.assertGreater(outcomes[0][0].verbose.left.openness+
                                       outcomes[0][0].verbose.right.openness,0)

        _,calls=model_calls(sequence)
        # Reference evaluates all 64 frames. Cached evaluates the initial image,
        # its in-place mutation, and both frames after model replacement.
        self.assertEqual(calls,68)
        self.assertGreaterEqual(len(ready_frames),28)
        self.assertNotEqual(states[20],states[31])
        self.assertEqual(cached.inference_cache_info,{'actual_model_runs':4,'cache_hits':60})
        self.assertEqual(reference.inference_cache_info,{'actual_model_runs':64,'cache_hits':0})
        snapshot=cached.inference_cache_info
        snapshot['cache_hits']=100
        self.assertEqual(cached.inference_cache_info['cache_hits'],60)

    def test_returned_arrays_do_not_mutate_cache_and_changed_input_is_recomputed(self):
        tracker=EyeTracker()
        image=np.zeros((100,200),dtype=np.uint8)

        def repeated():
            first=tracker.infer(image)
            expected=first.copy()
            first[:]=np.nan
            second=tracker.infer(image.copy())
            np.testing.assert_array_equal(second,expected)
            second[:]=-1
            np.testing.assert_array_equal(tracker.infer(np.asfortranarray(image)),expected)
            return expected

        original,calls=model_calls(repeated)
        self.assertEqual(calls,1)
        image[:]=255
        changed,calls=model_calls(lambda:tracker.infer(image))
        self.assertEqual(calls,1)
        self.assertFalse(np.array_equal(changed,original))
        with self.assertRaises(FormatError):tracker.infer(image.astype(np.int8))

    def test_parameter_and_graph_mutations_cannot_return_stale_raw_values(self):
        tracker=EyeTracker()
        image=np.zeros((100,200),dtype=np.uint8)
        original=tracker.infer(image).copy()
        name='fc6_10_bias'
        loaded=tracker.model.params[name]
        replacement=loaded.copy()
        tracker.model.params[name]=replacement
        replacement[0]=100000
        changed,calls=model_calls(lambda:tracker.infer(image))
        self.assertEqual(calls,1)
        self.assertNotEqual(changed[0],original[0])
        replacement[0]=np.nan
        with self.assertRaises(FormatError):tracker.infer(image)
        self.assertEqual(tracker.inference_cache_info['actual_model_runs'],3)

        tracker.model.params[name]=loaded
        np.testing.assert_array_equal(tracker.infer(image),original)
        heads=tracker.model.graph['heads']
        tracker.model.graph['heads']=[[0,0,0]]
        with self.assertRaisesRegex(ValueError,'output shape'):tracker.infer(image)
        tracker.model.graph['heads']=heads
        # Runtime shape lists can also be replaced independently of graph.
        tracker.model.shapes=[list(shape) for shape in tracker.model.shapes]
        tracker.model.shapes[-1]=[1,6]
        with self.assertRaises(FormatError):tracker.infer(image)
        self.assertEqual(tracker.inference_cache_info['actual_model_runs'],6)

    def test_custom_models_and_overridden_evaluators_keep_running_each_call(self):
        tracker=EyeTracker.__new__(EyeTracker)
        class Model:
            def __init__(self):self.calls=0
            def run(self,tensor):
                self.calls+=1
                return [np.full((1,5),self.calls,dtype=np.float32)]
        tracker.model=Model()
        image=np.zeros((100,200),dtype=np.uint8)
        self.assertEqual(tracker.infer(image)[0],1)
        self.assertEqual(tracker.infer(image)[0],2)

        tracker=EyeTracker()
        tracker.infer(image)
        tracker.model.run=Mock(side_effect=(
            [np.ones((1,5),dtype=np.float32)],
            [np.full((1,5),2,dtype=np.float32)]))
        self.assertEqual(tracker.infer(image)[0],1)
        self.assertEqual(tracker.infer(image)[0],2)
        self.assertEqual(tracker.model.run.call_count,2)


if __name__=='__main__':unittest.main()
