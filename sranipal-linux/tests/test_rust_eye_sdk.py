"""Verify the C boundary for v2 projection including overlapping caller buffers."""
import ctypes as C
from dataclasses import replace
from pathlib import Path
import unittest

from sranipal_linux.eye_tracker import EyeExpressionResult
from sranipal_linux.frames import EyeDataV2
from sranipal_linux.rust_eye_sdk import project_expressions, projection_library
from sranipal_linux.rust_library import default_library


@unittest.skipUnless(Path(default_library()).is_file(), 'Build the Rust numerical library first')
class RustEyeSdkBoundaryTests(unittest.TestCase):
    def fixture(self):
        measured = EyeDataV2()
        # Nonzero padding exposes reconstruction that unintentionally clears it.
        C.memset(C.byref(measured), 0xa5, C.sizeof(measured))
        measured.no_user = 0
        measured.frame_sequence = -(1 << 31)
        measured.timestamp = (1 << 31) - 1
        measured.verbose.left.validity = (1 << 63) + 1
        measured.verbose.right.validity = 1 << 63
        measured.verbose.combined.convergence_valid = 1
        measured.verbose.improvements.count = 10
        values = tuple((i - 5) / 7 for i in range(30))
        result = EyeExpressionResult(measured.frame_sequence, measured.timestamp, True, False, (), values)
        return result, measured

    def test_unaligned_frames_may_overlap_aligned_expression_input_and_each_other(self):
        result, measured = self.fixture()
        from sranipal_linux.eye_sdk import project_expressions as reference
        expected = reference(result, measured, backend='python')
        self.assertEqual(C.sizeof(measured), 240)
        for output_offset in (1, 131, 244):
            with self.subTest(output_offset=output_offset):
                storage = (C.c_uint8 * 512)(*([0x79] * 512))
                base = C.addressof(storage)
                C.memmove(base + 1, C.byref(measured), 240)
                processed = (C.c_float * 30).from_buffer(storage, 244)
                processed[:] = result.processed
                before = bytes(storage)
                status = projection_library().srl_eye_project_expressions(
                    base + 1, 240, result.frame_sequence, result.timestamp_ms, 1, 0,
                    base + 244, 30, base + output_offset, 240)
                self.assertEqual(status, 0)
                self.assertEqual(bytes(storage), before[:output_offset] + bytes(expected) + before[output_offset+240:])

    def test_rejected_foreign_arguments_leave_output_and_sentinels_unchanged(self):
        result, measured = self.fixture()
        values = (C.c_float * 30)(*result.processed)
        guarded = (C.c_uint8 * 242)(*([0x67] * 242))
        initial = bytes(guarded)
        args = [C.addressof(measured), 240, result.frame_sequence, result.timestamp_ms,
                1, 0, C.addressof(values), 30, C.addressof(guarded) + 1, 240]
        bad_arguments = [(0, None), (1, 239), (1, 241), (4, 2), (5, 255), (6, None),
                         (6, C.addressof(values) + 1), (7, 29), (7, 120), (8, None), (9, 241)]
        void_max = C.c_size_t(-1).value
        bad_arguments += [(0, void_max - 64), (6, void_max - 3), (8, void_max - 4)]
        for position, value, status in [(*case, 1) for case in bad_arguments] + [
                (2, 0, 2), (3, 0, 2), (4, 0, 2), (5, 1, 2)]:
            with self.subTest(position=position, value=value):
                copy = args.copy()
                copy[position] = value
                self.assertEqual(projection_library().srl_eye_project_expressions(*copy), status)
                self.assertEqual(bytes(guarded), initial)
        values[-1] = float('inf')
        self.assertEqual(projection_library().srl_eye_project_expressions(*args), 2)
        self.assertEqual(bytes(guarded), initial)

    def test_adapter_does_not_narrow_mismatched_metadata_and_returns_a_copy(self):
        result, measured = self.fixture()
        before = bytes(measured)
        actual = project_expressions(result, measured)
        self.assertEqual(bytes(measured), before)
        self.assertEqual(actual.left_expression.frown, C.c_float(result.processed[8]).value)
        for bad in [replace(result, frame_sequence=result.frame_sequence + (1<<32)),
                    replace(result, right_origin_valid=256), replace(result, processed=[0]*29),
                    replace(result, processed=[0]*29 + [1e100])]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                project_expressions(bad, measured)
        measured.no_user = 2
        with self.assertRaises(ValueError):
            project_expressions(result, measured)

    def test_active_pipeline_retains_projector_for_image_and_bypass_frames(self):
        import os
        from unittest.mock import patch
        import numpy as np
        from sranipal_linux.eye_pipeline import EyePipeline
        from sranipal_linux.eye_measurements import HtcCallbackSample
        from sranipal_linux.frames import Verbose
        import sranipal_linux.rust_eye_sdk as native

        pipelines = []
        for backend in ('python', 'rust'):
            with patch.dict(os.environ, SRANIPAL_LINUX_EYE_NUMERICS=backend,
                            SRANIPAL_LINUX_INFERENCE='python'):
                pipelines.append(EyePipeline())
        image = np.zeros((100, 200), dtype=np.uint8)
        measured = Verbose()
        measured.left.direction.z = .75
        measured.right.pupil_diameter_mm = 4.25
        # Change the environment after construction to verify that the active
        # stream keeps the same projector across gaze/image and bypass updates.
        with patch.dict(os.environ, SRANIPAL_LINUX_EYE_NUMERICS='python'), patch.object(
                native, 'project_expressions', wraps=native.project_expressions) as native_call:
            for i in range(36):
                measured.left.validity = 0x1f
                measured.right.validity = 0x1f ^ (i % 2)
                measured.left.openness = i / 36
                measured.right.openness = 1 - i / 36
                sample = HtcCallbackSample(i, 8*i, bytes(measured))
                bypass = 27 <= i < 31
                if i == 0:
                    outputs = [p.process_with_result(image, sample, frame_sequence=i,
                               timestamp_ms=8*i) for p in pipelines]
                else:
                    raw = None if bypass else (.95, .21, .62, .72, .82)
                    outputs = [p.process_raw_with_result(raw, sample, frame_sequence=i,
                               timestamp_ms=8*i, bypass=bypass) for p in pipelines]
                self.assertEqual(bytes(outputs[0][0]), bytes(outputs[1][0]))
                self.assertEqual(bytes(pipelines[0].tracker.postprocessor.memory),
                                 bytes(pipelines[1].tracker.postprocessor.memory))
            self.assertEqual(native_call.call_count, 36)
