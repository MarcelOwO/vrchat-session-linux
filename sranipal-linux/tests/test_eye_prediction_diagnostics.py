"""Observe actual numerical branches without changing their tracking history."""
import json
import struct
import unittest

import numpy as np

from sranipal_linux.eye_postprocess import EyePostprocessor
from sranipal_linux.eye_prediction_diagnostics import EyePredictionDiagnostics, prediction_diagnostic_row
from sranipal_linux.eye_tracker import EyeExpressionResult
from sranipal_linux.frames import Verbose


class EyePredictionDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.processor = EyePostprocessor()
        self.diagnostics = EyePredictionDiagnostics()
        self.sequence = 0

    def observe(self, raw, left_mask=9, right_mask=9):
        self.sequence += 1
        raw = tuple(float(value) for value in np.asarray(raw, dtype=np.float32))
        verbose = Verbose()
        verbose.left.validity, verbose.right.validity = left_mask, right_mask
        verbose.left.openness, verbose.right.openness = .125, .875
        processed = self.processor.step(raw, left_origin_valid=bool(left_mask & 1),
                                        right_origin_valid=bool(right_mask & 1))
        result = EyeExpressionResult(self.sequence, self.sequence * 8, bool(left_mask & 1),
                                     bool(right_mask & 1), raw, tuple(map(float, processed)))
        before = bytes(self.processor.memory)
        measured_before = bytes(verbose)
        row = self.diagnostics.observe(result, verbose, self.processor.memory)
        self.assertEqual(bytes(self.processor.memory), before)
        self.assertEqual(bytes(verbose), measured_before)
        json.dumps(row, allow_nan=False)
        return row

    def warmup(self):
        for _ in range(21):
            row = self.observe([.9, .8, .8, .2, .2])
        self.assertEqual(row['stage'], 'expressions')

    def test_presence_cycle_distinguishes_absence_reset_and_recovery_warmup(self):
        for number in range(1, 9):
            row = self.observe([0., .14, .14, .2, .2], 8, 8)
            self.assertEqual(row['stage'], 'absent')
            branch = 'absence_closed' if number <= 6 else 'absence_reset_open'
            self.assertEqual(row['branches'], {'left': branch, 'right': branch})
            self.assertEqual(row['processed'][2:4], [0., 0.] if number <= 6 else [1., 1.])
            self.assertEqual(row['state']['absence_frames'], number - 1)
        for number in range(1, 23):
            row = self.observe([.9, .14, .14, .2, .2], 8, 8)
            self.assertEqual(row['state']['presence_frames'], number - 1)
            self.assertEqual(row['stage'], 'warmup' if number <= 21 else 'expressions')
            if number <= 21:
                self.assertEqual(row['branches']['left'], 'warmup')
                self.assertEqual(row['processed'][2:4], [0., 0.])
        self.assertEqual(row['branches']['left'], 'proportional')
        report = self.diagnostics.report()
        self.assertEqual(report['stage_counts'], {'absent': 8, 'warmup': 21, 'expressions': 1})

    def test_mapping_observes_fractional_values_with_or_without_origin_validity(self):
        self.warmup()
        row = self.observe([.9, .4, 1., .2, .2], 25, 8)
        self.assertEqual(row['mapping_branches'], {'left': 'proportional', 'right': 'saturated_open'})
        self.assertEqual(row['branches'], row['mapping_branches'])
        self.assertAlmostEqual(row['processed'][2], .5)
        self.assertEqual(row['processed'][3], 1.)
        self.assertEqual(row['validity'], {'left': 25, 'right': 8})
        self.assertEqual(row['origin_valid'], {'left': True, 'right': False})
        self.assertEqual(row['wearable_openness'], {'left': .125, 'right': .875})
        self.assertEqual(row['state']['origin_invalid_frames'], {'left': 0, 'right': 1})
        row = self.observe([.9, .4, .4, .2, .2], 8, 8)
        self.assertEqual(row['stage'], 'expressions')
        self.assertEqual(row['branches'], {'left': 'proportional', 'right': 'proportional'})
        self.assertAlmostEqual(row['processed'][2], .5)
        self.assertAlmostEqual(row['processed'][3], .5)

    def test_bilateral_wide_coupling_is_distinct_from_raw_saturation(self):
        self.warmup()
        row = self.observe([.9, 1., .7, .2, .2])
        self.assertEqual(row['processed'][2:4], [1., 1.])
        self.assertEqual(row['mapping_branches'], {'left': 'saturated_open', 'right': 'proportional'})
        self.assertEqual(row['branches'], {'left': 'saturated_open', 'right': 'wide_coupling_open'})

    def test_low_openness_guard_can_persist_after_origin_validity_is_lost(self):
        self.warmup()
        for number in range(1, 12):
            row = self.observe([.9, 0., 0., .2, .2])
            self.assertEqual(row['mapping_branches']['left'], 'minimum_clamp')
            self.assertEqual(row['branches']['left'], 'minimum_clamp' if number <= 10 else 'low_openness_guard')
            self.assertEqual(row['state']['closed_valid_origin_frames']['left'], number)
        self.assertAlmostEqual(row['processed'][2], .1)
        row = self.observe([.9, 0., 0., .2, .2], 8, 8)
        self.assertEqual(row['branches']['left'], 'low_openness_guard')
        self.assertEqual(row['state']['closed_valid_origin_frames']['left'], 11)
        self.assertAlmostEqual(row['processed'][2], .1)

    def test_bypass_and_report_ownership_keep_state_bounded(self):
        verbose = Verbose()
        verbose.left.validity, verbose.right.validity = 25, 8
        result = EyeExpressionResult(7, 8, True, False, (), (0.,) * 30)
        before = bytes(self.processor.memory)
        row = self.diagnostics.observe(result, verbose, self.processor.memory, bypass=True)
        self.assertEqual(bytes(self.processor.memory), before)
        self.assertEqual(row['stage'], 'bypass')
        self.assertEqual(row['branches'], {'left': 'bypass', 'right': 'bypass'})
        self.assertEqual(row['raw'], [])
        self.assertEqual(self.diagnostics.report()['raw_ranges'], [None] * 5)
        row['branches']['left'] = 'changed by caller'
        self.assertEqual(self.diagnostics.report()['last_frame']['branches']['left'], 'bypass')
        report = self.diagnostics.report()
        report['last_frame']['processed'][0] = 20.
        report['stage_counts'].clear()
        self.assertEqual(self.diagnostics.report()['last_frame']['processed'][0], 0.)
        self.assertEqual(self.diagnostics.report()['stage_counts'], {'bypass': 1})
        for _ in range(300):
            self.observe([.9, .4, .8, .1, .2])
        report = self.diagnostics.report()
        self.assertEqual(report['frames'], 301)
        self.assertEqual(report['raw_frames'], 300)
        self.assertEqual(report['raw_ranges'][1], [float(np.float32(.4))] * 2)
        self.assertLess(len(json.dumps(report, allow_nan=False)), 4096)

    def test_invalid_inputs_do_not_advance_aggregate_counts(self):
        result = EyeExpressionResult(1, 1, False, False, (0.,) * 5, (0.,) * 30)
        with self.assertRaisesRegex(ValueError, '864'):
            self.diagnostics.observe(result, Verbose(), bytes(12))
        self.assertEqual(self.diagnostics.frames, 0)
        damaged = self.processor.memory.copy()
        struct.pack_into('<f', damaged, 0x80, float('nan'))
        with self.assertRaisesRegex(ValueError, 'finite state'):
            prediction_diagnostic_row(result, Verbose(), damaged)
        self.assertEqual(self.diagnostics.report()['last_frame'], None)


if __name__ == '__main__':
    unittest.main()
