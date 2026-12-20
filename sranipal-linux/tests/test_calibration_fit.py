import ctypes
import unittest
from unittest.mock import Mock, patch

from sranipal_linux.calibration_fit import (
    INITIAL_HEIGHT_POSITION, FitStage, FittingCancelled, fit_sample, guide_fit,
)
from sranipal_linux.frames import Verbose


class FittingTests(unittest.TestCase):
    def test_height_validity_strict_endpoints_and_arrow_directions(self):
        eyes = Verbose()
        eyes.left.validity = eyes.right.validity = 16
        for y, expected in ((.3, 'up'), (.35, 'boundary'), (.5, 'aligned'),
                            (.65, 'boundary'), (.8, 'down')):
            eyes.left.pupil_position.y = eyes.right.pupil_position.y = y
            cue, position = fit_sample('height', eyes)
            self.assertEqual(cue, expected)
            self.assertAlmostEqual(position, y)
        eyes.left.pupil_position.y, eyes.right.pupil_position.y = .1, .8
        self.assertEqual(fit_sample('height', eyes)[0], 'aligned')
        eyes.left.validity = 1
        self.assertEqual(fit_sample('height', eyes), ('no-data', None))

    def test_ipd_uses_origin_bit_pupil_x_and_clamped_effective_diameter(self):
        eyes = Verbose()
        eyes.left.validity = eyes.right.validity = 1
        for left, right, mm, expected in ((.5,.5,65,'aligned'), (.2,.4,65,'clockwise'),
                                          (.7,.5,65,'counterclockwise'), (.2,.8,68,'aligned'),
                                          (.8,.2,62,'aligned'), (.5,.5,59,'clockwise'),
                                          (.5,.5,72,'counterclockwise')):
            eyes.left.pupil_position.x, eyes.right.pupil_position.x = left, right
            self.assertEqual(fit_sample('ipd', eyes, ctypes.c_float(mm/1000).value)[0], expected)
        eyes.right.validity = 16
        self.assertEqual(fit_sample('ipd', eyes, .065), ('no-data', None))

    def test_debounce_missing_samples_and_strict_completion(self):
        fit = FitStage('height')
        self.assertEqual(fit.update('up', .375)[0], 'height')
        self.assertEqual(fit.update('up', .125)[0], 'up')
        cue, progress, complete = fit.update('aligned', 2.)
        self.assertEqual(cue, 'aligned')
        self.assertAlmostEqual(progress, 1.6/2.6)
        self.assertFalse(complete)
        self.assertEqual(fit.update('no-data', .5), ('no-data', 0., False))
        self.assertFalse(fit.update('aligned', 1.)[2])
        self.assertTrue(fit.update('aligned', .01)[2])
        fit.update('boundary', .5)
        self.assertFalse(fit.update('aligned', 2.)[2])

    def test_dial_indicator_uses_scene_curve_and_display_time_lerp(self):
        from sranipal_linux.calibration_fit import _handle_displacement
        from types import SimpleNamespace
        self.assertAlmostEqual(_handle_displacement(-1.), -.9999914169)
        self.assertEqual(_handle_displacement(1.), 1.)
        # At the middle of a cubic Hermite segment the tangent weights are ±1/8.
        expected = .5 + .3*(1.70730901 - 5.17068386)/8
        self.assertAlmostEqual(_handle_displacement(.15), expected)
        eyes = Verbose()
        for eye in (eyes.left, eyes.right):
            eye.validity = 17
            eye.pupil_position.x = eye.pupil_position.y = .5
        eyes.right.pupil_position.x = .65
        sample = SimpleNamespace(data=SimpleNamespace(verbose=eyes))
        presenter = Mock()
        now = [0.]
        presenter.clock.side_effect = lambda: now[0]
        presenter.sleep.side_effect = lambda dt: now.__setitem__(0, now[0]+dt)
        presenter.dashboard_visible.return_value = False
        presenter.read_ipd.return_value.selected_meters.return_value = .063
        with patch('sranipal_linux.calibration_fit.read_live_frame', return_value=sample):
            with self.assertRaises(TimeoutError):
                guide_fit(presenter, None, timeout=5.)
        positions = [call.kwargs['marker'][1] for call in presenter.show_fit_cue.call_args_list
                     if call.args[0] == 'clockwise']
        self.assertGreater(len(positions), 2)
        self.assertEqual(positions[0], 0.)
        self.assertAlmostEqual(positions[1], expected/6, places=5)
        self.assertTrue(all(a < b for a,b in zip(positions, positions[1:])))

    def test_fitting_markers_during_missing_data_and_recovery(self):
        height = FitStage('height')
        self.assertEqual(height.marker, ('height', .5125))
        height.update('up', .5, .25)
        height.update('no-data', .25)
        self.assertEqual((height.cue, height.marker, height.height_arrow), ('up', ('height', .25), 'up'))
        height.update('no-data', .25)
        self.assertEqual((height.cue, height.marker, height.height_arrow), ('no-data', ('height', .25), 'up'))
        height.update('aligned', .5, .49)
        self.assertEqual((height.cue, height.marker, height.height_arrow), ('aligned', ('height', .49), None))

        dial = FitStage('ipd')
        dial.update('aligned', .25, 0.)
        self.assertIsNone(dial.marker)
        dial.update('no-data', .5)
        self.assertEqual(dial.marker, ('ipd', 0.))
        dial.update('clockwise', .05, .6)
        self.assertEqual(dial.marker, ('ipd', .3))
        dial.update('no-data', .25)
        self.assertEqual((dial.cue, dial.marker), ('clockwise', ('ipd', .3)))
        dial.update('no-data', .25)
        self.assertEqual((dial.cue, dial.marker), ('no-data', ('ipd', .3)))
        dial.update('aligned', .05, 0.)
        self.assertEqual(dial.marker, ('ipd', .15))

    def test_fit_cue_pixels_on_dropout_and_completion(self):
        import numpy as np
        from sranipal_linux.calibration_visuals import CalibrationVisuals

        visuals = CalibrationVisuals()
        visuals._fit_cue = None
        visuals._fit_labels = None
        visuals.handle = 1
        visuals._place = Mock()
        uploads = []
        def capture(operation, *args):
            if operation == 'raw':
                _, data, width, height, channels = args
                uploads.append(np.frombuffer(ctypes.string_at(data, width*height*channels), np.uint8)
                               .reshape(height, width, channels))
        visuals._check = capture
        for cue, arrow in (('up','up'), ('no-data','up'), ('no-data',None), ('aligned',None), ('height-ok',None)):
            visuals.show_fit_cue(cue, .6 if cue == 'aligned' else 0., marker=('height', .25), height_arrow=arrow)
        self.assertEqual(len(uploads), 5)
        for image in uploads[:3]:
            self.assertTupleEqual(tuple(image[59, 9, :3]), (255, 255, 255))
        self.assertTrue(np.array_equal(uploads[0][31:52, 22:37], uploads[1][31:52, 22:37]))
        self.assertFalse(np.array_equal(uploads[1][31:52, 22:37], uploads[2][31:52, 22:37]))
        self.assertTupleEqual(tuple(uploads[-2][59, 9, :3]), (86, 217, 246))
        self.assertTupleEqual(tuple(uploads[-1][59, 9, :3]), (86, 217, 246))
        self.assertTupleEqual(tuple(uploads[-2][-1, 0, :3]), (92, 211, 183))
        self.assertTupleEqual(tuple(uploads[-1][-1, 0, :3]), (18, 18, 18))
        self.assertTupleEqual(tuple(uploads[-1][46, -32, :3]), (86, 217, 246))

    def test_both_stage_completion_holds_keep_markers_and_hide_progress(self):
        from types import SimpleNamespace
        eyes = Verbose()
        for eye in (eyes.left, eyes.right):
            eye.validity = 17
            eye.pupil_position.x = eye.pupil_position.y = .5
        sample = SimpleNamespace(data=SimpleNamespace(verbose=eyes))
        presenter = Mock()
        now = [0.]
        presenter.clock.side_effect = lambda: now[0]
        presenter.sleep.side_effect = lambda dt: now.__setitem__(0, now[0]+dt)
        presenter.dashboard_visible.return_value = False
        presenter.read_ipd.return_value.selected_meters.return_value = .065
        with patch('sranipal_linux.calibration_fit.read_live_frame', return_value=sample):
            guide_fit(presenter, None, timeout=12.)
        presenter.show_fit_cue.assert_any_call('height-ok', 0., marker=('height', .5))
        presenter.show_fit_cue.assert_any_call('ipd-ok', 0., marker=('ipd', 0.))

    def test_no_eye_data_times_out_or_dashboard_cancels_and_overlay_is_restored(self):
        for dashboard, exception in ((False, TimeoutError), (True, FittingCancelled)):
            now = [0.]
            presenter = Mock()
            presenter.clock.side_effect = lambda: now[0]
            presenter.sleep.side_effect = lambda dt: now.__setitem__(0, now[0]+dt)
            presenter.dashboard_visible.side_effect = lambda: dashboard and now[0] >= .45
            with self.subTest(dashboard=dashboard), patch('sranipal_linux.calibration_fit.read_live_frame', return_value=None):
                with self.assertRaises(exception):
                    guide_fit(presenter, None, timeout=.65)
            presenter.show_fit_cue.assert_any_call('no-data', 0., marker=('height', INITIAL_HEIGHT_POSITION),
                                                   height_arrow=None)
            presenter.end_fit.assert_called_once_with()
            presenter.read_ipd.assert_not_called()
