"""Hosted processing shares inputs, never continuous histories or device ownership."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_postprocess import EyePostprocessor
from sranipal_linux.eye_runtime import EyeRuntime, EyeRuntimeState
from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.frames import Verbose
from sranipal_linux.gaze_filter import GazeSmoother
from sranipal_linux.limited_image_conversion import LimitedImage, LimitedPair


class Session:
    def __init__(self):
        self.closed = False

    def decode_limited_pair(self, packet):
        return packet.value

    def decode_timed_htc_sample(self, packet):
        return packet.value

    def close(self):
        self.closed = True


class Model:
    def __init__(self):
        self.calls = 0

    def run(self, _):
        self.calls += 1
        return [np.asarray([[.9, .5, .6, .2, .3]], dtype=np.float32)]


class Hosted:
    def __init__(self, *, needs_raw=True, status=(), events=None):
        self.require_raw = needs_raw
        self.status = list(status)
        self.feeds = []
        self.drains = 0
        self.events = events

    def needs_raw(self):
        return self.require_raw

    def feed(self, measurement, image, raw, **metadata):
        self.feeds.append((measurement, image, raw, metadata))
        if self.events is not None:
            self.events.append('hosted')

    def drain_status(self):
        self.drains += 1
        records, self.status = tuple(self.status), []
        return records


def packet(opcode, value):
    return SimpleNamespace(message=SimpleNamespace(opcode=opcode), value=value)


def measurement(sequence, x=1.):
    verbose = Verbose()
    verbose.left.validity = verbose.right.validity = 3
    verbose.left.origin_mm.x = x
    verbose.left.openness = .75
    verbose.right.openness = .25
    return HtcCallbackSample(sequence, sequence*8, bytes(verbose))


def image_pair():
    return LimitedPair(LimitedImage(0, 1, 0, b'\x02'*10000),
                       LimitedImage(1, 1, 0, b'\x03'*10000))


def pipeline():
    tracker = EyeTracker.__new__(EyeTracker)
    tracker.postprocessor = EyePostprocessor()
    tracker.model = Model()
    return EyePipeline(tracker=tracker)


class HostedEyeRuntimeTests(unittest.TestCase):
    def runtime(self, **options):
        options.setdefault('publisher', lambda *args, **kwargs: None)
        options.setdefault('pipeline', pipeline())
        runtime = EyeRuntime(Session(), **options)
        self.addCleanup(runtime.close)
        return runtime

    def consume(self, runtime, sample):
        with patch('sranipal_linux.eye_tracker.preprocess_image', return_value=None):
            return runtime.consume(packet(0x505, sample))

    def test_attachment_is_validation_only_and_can_be_detached(self):
        runtime = self.runtime()
        hosted = Hosted()
        runtime.attach_hosted_eye(hosted)
        self.assertIs(runtime.hosted_eye, hosted)
        self.assertEqual((hosted.feeds, hosted.drains), ([], 0))
        self.assertEqual(runtime.pipeline.tracker.model.calls, 0)
        self.assertFalse(runtime.session.closed)
        with self.assertRaises(TypeError):
            runtime.attach_hosted_eye(object())
        self.assertIs(runtime.hosted_eye, hosted)
        runtime.attach_hosted_eye(None)
        self.assertIsNone(runtime.hosted_eye)
        runtime.close()
        with self.assertRaises(RuntimeError):
            runtime.attach_hosted_eye(hosted)

    def test_hosted_receives_unfiltered_measurement_and_one_shared_inference(self):
        events, published = [], []
        smoother = GazeSmoother()
        smoother.set_sensitivity(.007)
        clock = Mock(side_effect=(1., 1.01))
        def publish(frame, **kwargs):
            published.append((bytes(frame), kwargs['eye_aux']))
            events.append('continuous')
        runtime = self.runtime(publish_eye_image=True, publisher=publish,
                               gaze_smoother=smoother, gaze_clock=clock)
        hosted = Hosted(events=events)
        runtime.attach_hosted_eye(hosted)
        pair = image_pair()
        runtime.consume(packet(0x508, pair))
        first, second = measurement(1), measurement(2, 3.)
        self.consume(runtime, first)
        self.consume(runtime, second)
        self.assertEqual(events, ['continuous', 'hosted']*2)
        self.assertEqual(runtime.pipeline.tracker.model.calls, 2)
        self.assertEqual(clock.call_count, 2)
        self.assertIs(hosted.feeds[1][0], second)
        self.assertEqual(hosted.feeds[1][0].verbose.left.origin_mm.x, 3.)
        filtered = Verbose.from_buffer_copy(published[1][1][:200])
        self.assertTrue(1 < filtered.left.origin_mm.x < 3)
        self.assertEqual(hosted.feeds[1][1], pair.packed().tobytes())
        self.assertIsInstance(hosted.feeds[1][1], bytes)
        self.assertIsInstance(hosted.feeds[1][2], tuple)
        self.assertEqual(len(hosted.feeds[1][2]), 5)
        self.assertEqual(hosted.feeds[1][3]['gaze_time'], 1.01)
        self.assertEqual(hosted.feeds[1][3]['sequence'], 2)
        self.assertEqual(hosted.feeds[1][3]['timestamp_ms'], 16)
        self.assertEqual(hosted.feeds[1][3]['published_ns'],
                         runtime.last_publication['publication_complete_monotonic_ns'])
        self.assertEqual(hosted.drains, 2)

    def test_attachment_preserves_continuous_frames_auxiliary_and_history(self):
        outputs = [[], []]
        standalone = self.runtime(publish_eye_image=True,
            publisher=lambda frame, **kw: outputs[0].append((bytes(frame), kw)))
        attached = self.runtime(publish_eye_image=True,
            publisher=lambda frame, **kw: outputs[1].append((bytes(frame), kw)))
        attached.attach_hosted_eye(Hosted())
        for index in range(1, 5):
            for runtime in (standalone, attached):
                self.consume(runtime, measurement(index))
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(standalone.pipeline.tracker.postprocessor.memory,
                         attached.pipeline.tracker.postprocessor.memory)
        self.assertEqual(standalone.pipeline._last_outputs, attached.pipeline._last_outputs)
        self.assertEqual((standalone.pipeline.tracker.model.calls,
                          attached.pipeline.tracker.model.calls), (4, 4))

    def test_hidden_image_publication_still_shares_raw_without_second_model_run(self):
        runtime = self.runtime(publish_eye_image=False)
        hosted = Hosted()
        runtime.attach_hosted_eye(hosted)
        self.consume(runtime, measurement(1))
        self.assertEqual(runtime.pipeline.tracker.model.calls, 1)
        self.assertEqual(hosted.feeds[0][1], bytes(20000))
        self.assertEqual(len(hosted.feeds[0][2]), 5)

    def test_both_continuous_bypasses_only_infer_for_hosted_demand(self):
        for required in (False, True):
            with self.subTest(required=required):
                runtime = self.runtime(publish_eye_image=True)
                runtime.set_prediction_bypass(12, True)
                runtime.set_prediction_bypass(14, True)
                before = bytes(runtime.pipeline.tracker.postprocessor.memory)
                hosted = Hosted(needs_raw=required)
                runtime.attach_hosted_eye(hosted)
                self.consume(runtime, measurement(1))
                self.assertEqual(runtime.pipeline.tracker.model.calls, int(required))
                self.assertEqual(bytes(runtime.pipeline.tracker.postprocessor.memory), before)
                self.assertEqual(hosted.feeds[0][2] is not None, required)

    def test_wearable_only_feed_has_no_image_or_raw_and_does_not_infer(self):
        published = []
        runtime = self.runtime(association='wearable-only', publisher=published.append)
        hosted = Hosted(needs_raw=False, status=[(None, None, 0)])
        runtime.attach_hosted_eye(hosted)
        original = measurement(7)
        with patch('sranipal_linux.eye_runtime.time.monotonic_ns', return_value=12_000_999_999):
            self.consume(runtime, original)
        self.assertIs(hosted.feeds[0][0], original)
        self.assertEqual(hosted.feeds[0][1:3], (None, None))
        self.assertEqual(hosted.feeds[0][3]['gaze_time'], 12.)
        self.assertEqual(runtime.pipeline.tracker.model.calls, 0)
        self.assertEqual(hosted.status, [])
        self.assertEqual(len(published), 1)

    def test_only_actual_hosted_predictions_reach_status_dispatch(self):
        runtime = self.runtime(publish_eye_image=True)
        legacy, modern = (.8, .7, 0., 0., 0., 0.), (.6, .5)+(0.,)*28
        hosted = Hosted(status=[(legacy, None, 3), (None, modern, 4)])
        runtime.attach_hosted_eye(hosted)
        runtime._tracking_status = Mock()
        self.consume(runtime, measurement(1))
        self.assertEqual(runtime._tracking_status.publish.call_args_list,
                         [unittest.mock.call(None, legacy, scope=(frozenset({12}), 3)),
                          unittest.mock.call(modern, None, scope=(frozenset({14}), 4))])
        self.consume(runtime, measurement(2))
        self.assertEqual(runtime._tracking_status.publish.call_count, 2)
        self.assertEqual(hosted.drains, 2)

    def test_failed_continuous_publication_does_not_feed_hosted_module(self):
        runtime = self.runtime(publisher=Mock(side_effect=OSError('publication failed')))
        hosted = Hosted()
        runtime.attach_hosted_eye(hosted)
        with self.assertRaisesRegex(OSError, 'publication failed'):
            self.consume(runtime, measurement(1))
        self.assertEqual((hosted.feeds, hosted.drains), ([], 0))
        self.assertEqual(runtime.state, EyeRuntimeState.FAILED)


if __name__ == '__main__':
    unittest.main()
