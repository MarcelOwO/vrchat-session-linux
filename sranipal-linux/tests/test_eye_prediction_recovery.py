"""Numerical continuity while transport-owned eye runtimes are replaced."""
import math
import unittest
import numpy as np

from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.frames import Verbose
from test_eye_runtime import Session, packet, pair


class PredictionRecoveryTests(unittest.TestCase):
    def test_queued_status_uses_producing_generation_without_querying_current_owner(self):
        from sranipal_linux.eye_status import PredictorStatusState, PredictorStatusDispatch
        from unittest.mock import Mock
        state = PredictorStatusState()
        current = Mock(side_effect=AssertionError('A queued event already identifies its owner'))
        dispatch = PredictorStatusDispatch(Mock(return_value=0), state, lambda: 1, current)
        dispatch.publish((.9,.9), None, scope=({14}, 7))
        dispatch.publish((.9,.9), None, scope=({14}, 7))
        self.assertEqual(state.v2.history.histories[0][1:3], (1,1))
        dispatch.publish((.9,.9), None, scope=({14}, 8))
        self.assertEqual(state.v2_generation, 8)
        self.assertEqual(state.v2.history.histories[0][1:4], (0,0,1))
        current.assert_not_called()

    def test_status_reconnect_keeps_history_clock_and_uncertain_send(self):
        from sranipal_linux.eye_status import PredictorStatusState, PredictorStatusDispatch
        from unittest.mock import Mock
        state = PredictorStatusState()
        first, second = Mock(return_value=0), Mock(return_value=0)
        now = [2_000_000_000]
        active = [((14,),0)]
        def dispatch(sender):
            return PredictorStatusDispatch(sender,state,lambda:now[0],lambda:active[0])
        original = dispatch(first)
        original.publish((.9,.9),None)
        first.assert_called_once()
        previous = state.v2.history.histories
        recovered = dispatch(second)
        now[0] += 1
        recovered.publish((.9,.9),None)
        second.assert_not_called()
        self.assertEqual(state.v2.last_success_ns,2_000_000_000)
        self.assertEqual(state.v2.history.histories[0][1:3],(1,1))
        self.assertEqual(previous[0][1],1)
        # A new predictor generation, unlike a device reconnect, resets its bins.
        active[0] = ((14,),1)
        recovered.publish((.9,.9),None)
        second.assert_called_once()
        self.assertEqual(state.v2.history.histories[0][1:4],(0,0,1))
        now[0] += 1_000_000_001
        second.side_effect = OSError('send outcome unknown')
        with self.assertRaises(OSError):recovered.publish((.9,.9),None)
        last = Mock(return_value=0)
        with self.assertRaisesRegex(RuntimeError,'unresolved'):
            dispatch(last).publish((.9,.9),None)
        last.assert_not_called()

    def test_recovered_predictions_match_uninterrupted_histories_for_both_versions(self):
        pipelines = [EyePipeline(),EyePipeline()]
        raw = [np.array([.95,.6,.55,.1,.1],dtype=np.float32)]
        outputs = [[],[]]
        for pipeline in pipelines:
            pipeline.tracker.infer = lambda image:raw[0]
        def runtime(index):
            result = EyeRuntime(Session(),pipeline=pipelines[index],publish_eye_image=True,
                publisher=lambda frame,eye_aux:outputs[index].append((bytes(frame),eye_aux)))
            self.addCleanup(result.close)
            return result
        reference, recovered = runtime(0), runtime(1)
        changes = {45:(True,False), 95:(False,True), 135:(True,True),
                   165:(False,False), 215:(False,True), 255:(False,False)}
        reopenings = {70,110,150,200,230,290}
        for number in range(360):
            raw[0] = np.array([.95, .4+.25*math.sin(number/12),
                              .4+.22*math.cos(number/15), .15,.2],dtype=np.float32)
            if number in changes:
                for current in (reference,recovered):
                    for kind, bypass in zip((12,14),changes[number]):
                        current.set_prediction_bypass(kind,bypass)
            if number in reopenings:
                recovered.close()
                recovered = runtime(1)
                self.assertIsNone(recovered.latest_image)
                self.assertEqual(recovered.frames_published,0)
                self.assertEqual(recovered.last_image_update_ns,[None,None])
            measured = Verbose()
            measured.left.validity = 9 if number%5 else 8
            measured.right.validity = 9 if number%7 else 8
            measured.left.openness = .2
            measured.right.openness = .8
            sample = HtcCallbackSample(number,number*8,bytes(measured))
            for current in (reference,recovered):
                current.consume(packet(0x508,pair(number)))
                current.consume(packet(0x505,sample))
            self.assertEqual(outputs[0][-1],outputs[1][-1],f'frame {number}')
            self.assertEqual(pipelines[0].tracker.postprocessor.memory,pipelines[1].tracker.postprocessor.memory)
            self.assertEqual(pipelines[0].prediction_history,pipelines[1].prediction_history)
        self.assertIsNotNone(pipelines[1].prediction_history.legacy_memory)
        self.assertEqual(len(outputs[1]),360)

    def test_wearable_fallback_does_not_mutate_retained_image_history(self):
        pipeline = EyePipeline()
        before = bytes(pipeline.tracker.postprocessor.memory)
        pipeline.prediction_history.legacy_values = (.1,.2,.3,.4,.5,.6)
        runtime = EyeRuntime(Session(),pipeline=pipeline,publish_eye_image=True,publisher=lambda frame:None)
        runtime.use_wearable_measurements()
        runtime.consume(packet(0x505,HtcCallbackSample(1,1,bytes(Verbose()))))
        runtime.close()
        self.assertEqual(bytes(pipeline.tracker.postprocessor.memory),before)
        recovered = EyeRuntime(Session(),pipeline=pipeline,publish_eye_image=True,publisher=lambda *args,**kwargs:None)
        self.addCleanup(recovered.close)
        self.assertEqual(recovered.prediction_history.legacy_values,(.1,.2,.3,.4,.5,.6))

    def test_new_pipeline_has_independent_history(self):
        first, second = EyePipeline(), EyePipeline()
        runtime = EyeRuntime(Session(),pipeline=first,publish_eye_image=True)
        self.addCleanup(runtime.close)
        runtime.set_prediction_bypass(14,True)
        self.assertTrue(first.prediction_history.v2_bypass)
        self.assertFalse(second.prediction_history.v2_bypass)
