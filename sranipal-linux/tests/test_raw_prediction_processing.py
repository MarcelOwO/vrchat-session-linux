"""Inference can be shared without sharing numerical histories or device I/O."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_postprocess import EyePostprocessor
from sranipal_linux.eye_tracker import EyeExpressionResult, EyeTracker
from sranipal_linux.frames import Verbose
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
from sranipal_linux.lip_tracker import LipTracker, LipTrackerDual, LipTrackerV1


class Model:
    def __init__(self, raw):
        self.raw = np.asarray(raw, dtype=np.float32)
        self.calls = 0

    def run(self, _):
        self.calls += 1
        return [self.raw.reshape(1, -1).copy()]


def eye_tracker():
    tracker = EyeTracker.__new__(EyeTracker)
    tracker.postprocessor = EyePostprocessor()
    tracker.model = Model([.9, .5, .6, .2, .3])
    return tracker


def lip_tracker(kind):
    tracker = kind.__new__(kind)
    tracker.model = Model([.95] + [.4] * 29)
    tracker.postprocessor = LipPostprocessorV1() if kind is LipTrackerV1 else LipPostprocessor()
    if kind is LipTrackerDual:
        tracker.legacy_postprocessor = LipPostprocessorV1()
    return tracker


def lip_history(tracker):
    processors = [tracker.postprocessor]
    if isinstance(tracker, LipTrackerDual):
        processors.append(tracker.legacy_postprocessor)
    return tuple((bytes(processor.memory), processor.output.tobytes()) for processor in processors)


def lip_frames(frame):
    return tuple(bytes(value) for value in (frame if isinstance(frame, tuple) else (frame,)))


def measurement(index):
    verbose = Verbose()
    verbose.left.validity = 9
    verbose.right.validity = 9 if index % 4 else 8
    verbose.left.openness, verbose.right.openness = .3, .8
    return HtcCallbackSample(index, index * 8, bytes(verbose))


class RawProcessingTests(unittest.TestCase):
    def test_one_eye_inference_feeds_independent_histories_without_aliasing(self):
        first, second = eye_tracker(), eye_tracker()
        with patch('sranipal_linux.eye_tracker.preprocess_image', return_value=None):
            raw = first.infer(None)
        raw.setflags(write=False)
        untouched = bytes(second.postprocessor.memory)
        options = dict(timestamp_ms=4, left_origin_valid=True, right_origin_valid=True)
        for index in range(30):
            result = first.process_raw(raw, frame_sequence=index, **options)
        self.assertEqual(bytes(second.postprocessor.memory), untouched)
        second.process_raw(raw, frame_sequence=0, **options)
        self.assertNotEqual(first.postprocessor.memory, second.postprocessor.memory)
        self.assertIsNot(first.postprocessor.memory, second.postprocessor.memory)
        self.assertEqual((first.model.calls, second.model.calls), (1, 0))
        recorded_raw = result.raw
        raw.setflags(write=True)
        raw[:] = 0
        self.assertEqual(recorded_raw, tuple(float(x) for x in first.model.raw))

    def test_eye_image_and_raw_pipeline_outputs_and_histories_match(self):
        image_tracker, raw_tracker = eye_tracker(), eye_tracker()
        image_pipeline, raw_pipeline = EyePipeline(tracker=image_tracker), EyePipeline(tracker=raw_tracker)
        values = np.random.default_rng(48).uniform(.1, .9, (230, 5)).astype(np.float32)
        values[:, 0] = .9
        values[62:73, 0] = 0
        with patch('sranipal_linux.eye_tracker.preprocess_image', return_value=None):
            for index, raw in enumerate(values):
                image_tracker.model.raw = raw
                sample = measurement(index)
                options = dict(frame_sequence=index, timestamp_ms=index * 8)
                actual = image_pipeline.process_with_result(None, sample, **options)
                expected = raw_pipeline.process_raw_with_result(raw, sample, **options)
                self.assertEqual(bytes(actual[0]), bytes(expected[0]))
                self.assertEqual(actual[1], expected[1])
                self.assertEqual(image_tracker.postprocessor.memory, raw_tracker.postprocessor.memory)
                self.assertEqual(image_pipeline._last_outputs, raw_pipeline._last_outputs)
        self.assertEqual((image_tracker.model.calls, raw_tracker.model.calls), (230, 0))

    def test_eye_bypass_preserves_history_outputs_and_optional_raw_inference(self):
        tracker = eye_tracker()
        pipeline = EyePipeline(tracker=tracker)
        sample = measurement(1)
        for index in range(30):
            pipeline.process_raw_with_result(tracker.model.raw, sample, frame_sequence=index, timestamp_ms=index)
        memory, outputs = bytes(tracker.postprocessor.memory), pipeline._last_outputs
        with patch('sranipal_linux.eye_tracker.preprocess_image', return_value=None):
            for require_raw in (False, True):
                supplied = tracker.model.raw if require_raw else None
                options = dict(frame_sequence=31, timestamp_ms=31, bypass=True)
                image_result = pipeline.process_with_result(None, sample, require_raw=require_raw, **options)
                raw_result = pipeline.process_raw_with_result(supplied, sample, **options)
                self.assertEqual(bytes(image_result[0]), bytes(raw_result[0]))
                self.assertEqual(image_result[1], raw_result[1])
                self.assertEqual(bytes(tracker.postprocessor.memory), memory)
                self.assertEqual(pipeline._last_outputs, outputs)
        self.assertEqual(tracker.model.calls, 1)

    def test_image_pipeline_preserves_injected_process_image_only_tracker(self):
        result = EyeExpressionResult(1, 8, True, True, (.9,) * 5, (0.,) * 30)
        tracker = SimpleNamespace(postprocessor=EyePostprocessor(), process_image=Mock(return_value=result))
        image = object()
        actual = EyePipeline(tracker=tracker).process_with_result(
            image, measurement(1), frame_sequence=1, timestamp_ms=8)
        self.assertIs(actual[1], result)
        tracker.process_image.assert_called_once_with(
            image, frame_sequence=1, timestamp_ms=8, left_origin_valid=True, right_origin_valid=True)

    def test_raw_eye_projection_failure_rolls_back_history_and_cached_outputs(self):
        from sranipal_linux.eye_status import EyeStatusHistory
        tracker = eye_tracker()
        status = EyeStatusHistory.fresh_process()
        pipeline = EyePipeline(tracker=tracker, status_history=status)
        before = bytes(tracker.postprocessor.memory), pipeline._last_outputs, status.histories, status.index
        with patch('sranipal_linux.eye_pipeline.project_expressions', side_effect=ValueError('projection failed')):
            with self.assertRaisesRegex(ValueError, 'projection failed'):
                pipeline.process_raw_with_result(tracker.model.raw, measurement(1), frame_sequence=1, timestamp_ms=8)
        self.assertEqual((bytes(tracker.postprocessor.memory), pipeline._last_outputs,
                          status.histories, status.index), before)
        self.assertEqual(tracker.model.calls, 0)

    def test_raw_eye_numerical_failure_rolls_back_tracker_memory(self):
        tracker = eye_tracker()
        before = bytes(tracker.postprocessor.memory)
        def fail(*_, **__):
            tracker.postprocessor.memory[0] = 100
            raise ArithmeticError('numerical failure')
        with patch.object(tracker.postprocessor, 'step', side_effect=fail):
            with self.assertRaisesRegex(ArithmeticError, 'numerical failure'):
                tracker.process_raw(tracker.model.raw, frame_sequence=1, timestamp_ms=8,
                                    left_origin_valid=True, right_origin_valid=True)
        self.assertEqual(bytes(tracker.postprocessor.memory), before)

    def test_raw_eye_result_construction_failure_rolls_back_completed_step(self):
        tracker = eye_tracker()
        before = bytes(tracker.postprocessor.memory)
        with patch('sranipal_linux.eye_tracker.EyeExpressionResult', side_effect=RuntimeError('result failed')):
            with self.assertRaisesRegex(RuntimeError, 'result failed'):
                tracker.process_raw(tracker.model.raw, frame_sequence=1, timestamp_ms=8,
                                    left_origin_valid=True, right_origin_valid=True)
        self.assertEqual(bytes(tracker.postprocessor.memory), before)

    def test_raw_eye_status_uncertainty_blocks_before_processing(self):
        from sranipal_linux.eye_status import EyeStatusController, EyeStatusHistory, EyeStatusScheduler
        tracker = eye_tracker()
        controller = EyeStatusController(EyeStatusScheduler(EyeStatusHistory.fresh_process()), lambda _: 0)
        pipeline = EyePipeline(tracker=tracker, status_controller=controller)
        with patch.object(controller, 'check_ready', side_effect=RuntimeError('unresolved')):
            with patch.object(tracker, 'process_raw', wraps=tracker.process_raw) as process:
                with self.assertRaisesRegex(RuntimeError, 'unresolved'):
                    pipeline.process_raw_with_result(tracker.model.raw, measurement(1), frame_sequence=1, timestamp_ms=8)
                process.assert_not_called()

    def test_one_lip_inference_feeds_independent_single_and_dual_histories(self):
        source = lip_tracker(LipTracker)
        with patch('sranipal_linux.lip_tracker.preprocess_image', return_value=None):
            raw = source.predict_image(None)
        raw.setflags(write=False)
        legacy, modern, dual = (lip_tracker(kind) for kind in (LipTrackerV1, LipTracker, LipTrackerDual))
        pristine = lip_history(dual)
        for index in range(30):
            a = legacy.process_raw(raw, frame_sequence=index, timestamp_ms=index)
            b = modern.process_raw(raw, frame_sequence=index, timestamp_ms=index)
            combined = dual.process_raw(raw, frame_sequence=index, timestamp_ms=index)
            self.assertEqual(lip_frames(combined), (bytes(a), bytes(b)))
        self.assertNotEqual(lip_history(dual), pristine)
        self.assertIsNot(legacy.postprocessor.memory, dual.legacy_postprocessor.memory)
        self.assertIsNot(modern.postprocessor.memory, dual.postprocessor.memory)
        saved = lip_history(dual)
        legacy.process_raw(raw, frame_sequence=31, timestamp_ms=31)
        self.assertEqual(lip_history(dual), saved)
        self.assertEqual([tracker.model.calls for tracker in (source, legacy, modern, dual)], [1, 0, 0, 0])
        # Output structs and source raw vectors never alias processor storage.
        a.weights[0] = 999
        raw.setflags(write=True)
        raw[:] = 0
        self.assertEqual(lip_history(dual), saved)

    def test_every_lip_image_path_matches_its_raw_entrypoint(self):
        values = np.random.default_rng(49).uniform(.1, .8, (175, 30)).astype(np.float32)
        values[:, 0] = .95
        values[60:90, 0] = .1
        for kind in (LipTracker, LipTrackerV1, LipTrackerDual):
            with self.subTest(kind=kind.__name__):
                image_tracker, raw_tracker = lip_tracker(kind), lip_tracker(kind)
                with patch('sranipal_linux.lip_tracker.preprocess_image', return_value=None):
                    for index, raw in enumerate(values):
                        image_tracker.model.raw = raw
                        options = dict(frame_sequence=index, timestamp_ms=index * 16)
                        actual = image_tracker.process_image(None, **options)
                        expected = raw_tracker.process_raw(raw, **options)
                        self.assertEqual(lip_frames(actual), lip_frames(expected))
                        self.assertEqual(lip_history(image_tracker), lip_history(raw_tracker))
                self.assertEqual((image_tracker.model.calls, raw_tracker.model.calls), (175, 0))

    def test_raw_lip_failure_restores_all_histories_and_presence_score(self):
        for kind in (LipTracker, LipTrackerV1, LipTrackerDual):
            with self.subTest(kind=kind.__name__):
                tracker = lip_tracker(kind)
                tracker.last_presence_score = .25
                before = lip_history(tracker)
                def fail(_):
                    tracker.postprocessor.memory[0x118] = 100
                    tracker.postprocessor.output.fill(99)
                    raise ArithmeticError('numerical failure')
                with patch.object(tracker.postprocessor, 'step', side_effect=fail):
                    with self.assertRaisesRegex(ArithmeticError, 'numerical failure'):
                        tracker.process_raw(tracker.model.raw, frame_sequence=1, timestamp_ms=8)
                self.assertEqual(lip_history(tracker), before)
                self.assertEqual(tracker.last_presence_score, .25)

    def test_raw_lip_packaging_failure_rolls_back_completed_steps(self):
        for kind in (LipTracker, LipTrackerV1, LipTrackerDual):
            with self.subTest(kind=kind.__name__):
                tracker = lip_tracker(kind)
                tracker.last_presence_score = .25
                before = lip_history(tracker)
                target = 'validate_frame' if kind is LipTrackerV1 else 'sdk_lip_frame'
                with patch('sranipal_linux.lip_tracker.' + target, side_effect=RuntimeError('packaging failed')):
                    with self.assertRaisesRegex(RuntimeError, 'packaging failed'):
                        tracker.process_raw(tracker.model.raw, frame_sequence=1, timestamp_ms=8)
                self.assertEqual(lip_history(tracker), before)
                self.assertEqual(tracker.last_presence_score, .25)

    def test_raw_validation_and_metadata_failures_do_not_advance_histories(self):
        tracker = eye_tracker()
        pipeline = EyePipeline(tracker=tracker)
        before = bytes(tracker.postprocessor.memory)
        for raw in (None, [1] * 4, [float('nan')] * 5, [-1] * 5):
            with self.subTest(eye_raw=raw), self.assertRaises(ValueError):
                pipeline.process_raw_with_result(raw, measurement(1), frame_sequence=1, timestamp_ms=8)
            self.assertEqual(bytes(tracker.postprocessor.memory), before)
        for raw in ([1] * 4, [float('inf')] * 5, [-1] * 5):
            with self.assertRaises(ValueError):
                pipeline.process_raw_with_result(raw, measurement(1), frame_sequence=1, timestamp_ms=8, bypass=True)
        with self.assertRaises(ValueError):
            tracker.process_image(None, frame_sequence=True, timestamp_ms=8,
                                  left_origin_valid=True, right_origin_valid=True)
        with self.assertRaises(ValueError):
            tracker.process_raw(tracker.model.raw, frame_sequence=1, timestamp_ms=8,
                                left_origin_valid=1, right_origin_valid=True)
        self.assertEqual(tracker.model.calls, 0)
        for kind in (LipTracker, LipTrackerV1, LipTrackerDual):
            tracker = lip_tracker(kind)
            before = lip_history(tracker)
            for raw in ([1] * 29, [float('nan')] * 30, [-1] * 30):
                with self.subTest(kind=kind.__name__), self.assertRaises(ValueError):
                    tracker.process_raw(raw, frame_sequence=1, timestamp_ms=8)
                self.assertEqual(lip_history(tracker), before)
            with self.assertRaises(ValueError):
                tracker.process_image(None, frame_sequence=1, timestamp_ms=True)
            self.assertEqual(tracker.model.calls, 0)


if __name__ == '__main__':
    unittest.main()
