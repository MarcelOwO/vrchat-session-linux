import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux import gaze_validation as validation
from sranipal_linux.frames import EyeDataV2


class GazeValidationTests(unittest.TestCase):
    def test_openxr_fixation_requires_a_submitted_target_around_the_sample_window(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from sranipal_linux.openxr_overlay_transport import OpenXROverlayError

        for failing_confirmation in (1, 2):
            events = []
            def confirm():
                events.append('frame')
                if events.count('frame') == failing_confirmation:
                    raise OpenXROverlayError('frame submission failed')
            presenter = SimpleNamespace(present=lambda *args: events.append('present'),
                                        wait=lambda _: events.append('settle'),
                                        confirm_visible_target=confirm)
            with self.subTest(failure=failing_confirmation), redirect_stderr(StringIO()), patch.object(
                    validation, 'measure', side_effect=lambda *a, **kw: events.append('sample') or {}):
                with self.assertRaisesRegex(OpenXROverlayError, 'frame submission failed'):
                    validation.measure_fixations(presenter, lambda: None, seconds=1, settle_seconds=.5)
            expected = ['present', 'settle', 'frame']
            if failing_confirmation == 2:
                expected.extend(['sample', 'frame'])
            self.assertEqual(events, expected)

    def test_automatic_fixations_use_dashboard_axes_and_wait_before_each_observation(self):
        import io
        import json
        from contextlib import redirect_stdout, redirect_stderr
        calls = []
        with patch.object(validation, 'OpenVRCalibrationPresenter') as factory, patch('builtins.input', side_effect=AssertionError), patch.object(
                validation, 'measure', side_effect=lambda *a, **kw: calls.append(('sample', a[0], kw)) or {'binocular_samples':1}), \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            presenter = factory.return_value.__enter__.return_value
            presenter.present.side_effect = lambda point, i, n: calls.append(('present', i))
            presenter.wait.side_effect = lambda seconds: calls.append(('wait', seconds))
            self.assertEqual(validation.main(['--library','overlay','--settle-seconds','2']), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['settle_seconds'], 2.)
        self.assertEqual(report['ray_model'], validation.DASHBOARD_RAY_MODEL)
        self.assertEqual(report['sdk_from_openvr'][0], [1,0,0,0])
        self.assertEqual(report['sdk_direction_from_openvr'][0], [-1,0,0])
        for index, target in enumerate(report['targets']):
            show, wait, sample = calls[index*3:index*3+3]
            self.assertEqual((show,wait), (('present',index),('wait',2.)))
            self.assertEqual(sample[:2], ('sample',tuple(target['openvr_target_m'])))
            self.assertTrue(sample[2]['dashboard'])
            self.assertIsNone(sample[2]['sdk_from_openvr'])

    def test_dashboard_geometry_hits_an_off_axis_target_from_each_distinct_eye_origin(self):
        data = EyeDataV2()
        target = (.2,.1,-1.5)
        for eye,x in ((data.verbose.left,32),(data.verbose.right,-32),(data.verbose.combined.eye,8)):
            eye.validity = 3
            eye.origin_mm.x,eye.origin_mm.y,eye.origin_mm.z = x,-10,20
            eye.direction.x,eye.direction.y,eye.direction.z = -(target[0]-x*.001),.11,1.48
        ticks = iter((0,1,3))
        report = validation.measure(target,3e-9,lambda:SimpleNamespace(identity=1,published_monotonic_ns=1,data=data),
                                    dashboard=True,clock=lambda:next(ticks),sleep=lambda _:None)
        self.assertEqual(report['binocular_samples'],1)
        for summary in report['eyes'].values():
            for metric in ('median_error_deg','median_horizontal_error_deg','median_vertical_error_deg'):
                self.assertAlmostEqual(summary[metric],0.,places=5)
        projected = validation.transform(target,((-1,0,0,0),(0,1,0,0),(0,0,-1,0)))
        self.assertGreater(validation.angular_error(data.verbose.left,projected),2.)
        data.verbose.left.validity = 2
        self.assertIsNone(validation._gaze_rays(data.verbose.left,target,dashboard=True))

    def test_target_ray_starts_at_each_eye_and_flags_are_required(self):
        eye = EyeDataV2().verbose.left
        eye.validity = 3
        eye.origin_mm.x = 32
        eye.direction.z = 1
        self.assertEqual(validation.angular_error(eye, (.032, 0, 2)), 0)
        self.assertAlmostEqual(validation.angular_error(eye, (1.032, 0, 1)), 45)
        self.assertEqual(validation.angular_error(eye, (.032, 0, -1)), 180)
        for flags in (0, 1, 2):
            eye.validity = flags
            self.assertIsNone(validation.angular_error(eye, (.032, 0, 2)))

    def test_measure_ignores_prior_fixation_and_repeated_frames(self):
        frame = EyeDataV2()
        frame.verbose.left.validity = 3
        frame.verbose.left.direction.z = 1
        frames = iter(SimpleNamespace(identity=n, published_monotonic_ns=n, data=frame)
                      for n in (8, 12, 12, 14))
        ticks = iter((10, 11, 12, 13, 14, 20))
        result = validation.measure((0,0,2), 1e-8, lambda: next(frames),
                                    clock=lambda: next(ticks), sleep=lambda _: None)
        self.assertEqual(result['distinct_publications'], 2)
        self.assertEqual(result['eyes']['left']['usable_samples'], 2)
        self.assertIsNone(result['eyes']['right']['median_error_deg'])

    def test_command_uses_all_five_targets_and_reports_missing_eye(self):
        import io
        import json
        from contextlib import redirect_stdout, redirect_stderr
        empty = {'binocular_samples': 0, 'eyes': {'left': {'usable_samples': 2}, 'right': {'usable_samples': 2}}}
        with patch.object(validation, 'OpenVRCalibrationPresenter') as overlay, patch(
            'builtins.input', return_value=''
        ), patch.object(validation, 'measure', return_value=empty), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = validation.main(['--library', 'fake', '--sdk-from-openvr',
                                    '-1','0','0','0','0','1','0','0','0','0','-1','0'])
        self.assertEqual(code, 2)
        targets = json.loads(out.getvalue())['targets']
        self.assertEqual(len(targets), 5)
        self.assertEqual(overlay.return_value.__enter__.return_value.present.call_count, 5)
        x,y,z = targets[1]['openvr_target_m']
        self.assertEqual(targets[1]['sdk_target_m'], [-x,y,-z])

    def test_reversed_horizontal_axis_is_visible_in_headset_coordinates(self):
        import math
        # OpenVR right maps to SDK +Y; translation must never rotate a ray.
        rows = ((0., 1., 0., .2), (1., 0., 0., .3), (0., 0., -1., .4))
        frame = EyeDataV2()
        eye = frame.verbose.left
        eye.validity = 3
        eye.origin_mm.x, eye.origin_mm.y, eye.origin_mm.z = 200, 300, 400
        eye.direction.y, eye.direction.z = -.5, 1.
        target = validation.transform((.5, 0., -1.), rows)
        ticks = iter((0, 1, 10))
        report = validation.measure(target, 1e-8,
            lambda: SimpleNamespace(identity=1, published_monotonic_ns=1, data=frame),
            sdk_from_openvr=rows, clock=lambda: next(ticks), sleep=lambda _: None)
        left = report['eyes']['left']
        degrees = 2 * math.degrees(math.atan(.5))
        self.assertAlmostEqual(left['median_error_deg'], degrees)
        self.assertAlmostEqual(left['median_horizontal_error_deg'], -degrees)
        self.assertAlmostEqual(left['median_vertical_error_deg'], 0.)
        self.assertIsNone(report['eyes']['right']['median_horizontal_error_deg'])
        self.assertEqual(validation._signed_difference(-179, 179), 2)
        self.assertEqual(validation._circular_median([-179, 179]), -180)
        self.assertIsNone(validation._circular_median([0, 180]))

    def test_vertical_ray_has_elevation_and_no_azimuth(self):
        rows = ((1,0,0,0),(0,1,0,0),(0,0,1,0))
        self.assertEqual(validation._openvr_angles((0,1,0),rows), (None,90.))

    def test_binocular_count_requires_two_finite_rays_in_the_same_publication(self):
        frames = []
        for index, (left, right) in enumerate(((1, 0), (0, 1), (1, float('inf')),
                                                (float('nan'), 1), (1, 1)), start=1):
            frame = EyeDataV2()
            for eye, z in ((frame.verbose.left, left), (frame.verbose.right, right)):
                eye.validity = 3
                eye.direction.z = z
            frames.append(SimpleNamespace(identity=index, published_monotonic_ns=index, data=frame))
        ticks = iter((0, 1, 2, 3, 4, 5, 10))
        read = iter(frames).__next__
        result = validation.measure((0, 0, 2), 1e-8, read, clock=ticks.__next__, sleep=lambda _: None)
        self.assertEqual(result['binocular_samples'], 1)
        for side in ('left', 'right'):
            self.assertEqual(result['eyes'][side]['usable_samples'], 3)
            self.assertEqual(result['eyes'][side]['mean_error_deg'], 0)

    def test_sdk_reader_uses_public_native_abi_and_releases_eye_v2(self):
        import os
        import tempfile
        from pathlib import Path
        from sranipal_linux.frames import publish
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {'SRANIPAL_LINUX_FRAME_DIR': directory}):
            frame = EyeDataV2()
            frame.timestamp = 543
            publish(frame)
            with validation.sdk_reader(library) as read:
                self.assertEqual(read().identity, (0, 543))
                frame.frame_sequence = 17
                frame.verbose.left.direction.z = 1
                publish(frame)
                sample = read()
                self.assertEqual(sample.identity, (17, 543))
                self.assertEqual(sample.data.verbose.left.direction.z, 1)
                Path(directory, 'eye.frame').unlink()
                self.assertIsNone(read())
            with self.assertRaisesRegex(RuntimeError, 'GetEyeData_v2 returned -2'):
                read()

    def test_fixation_cli_recovers_completed_targets_on_native_stall_or_crash(self):
        from contextlib import redirect_stderr, redirect_stdout
        import io
        import json
        import multiprocessing
        import os
        from pathlib import Path
        import subprocess
        import tempfile
        from sranipal_linux.gaze_comparison import compare

        def one_sample(target, seconds, read, **kwargs):
            return {'binocular_samples': 0, 'frame_sequence': read().data.frame_sequence, 'eyes': {}}

        with tempfile.TemporaryDirectory() as name:
            library = Path(name) / 'eye.so'
            subprocess.run(['cc', '-shared', '-fPIC', Path(__file__).parent / 'native/eye_validation_v2_sdk.c',
                            '-o', library], check=True)
            for fault, finished, reason in [('Initial', 0, 'Initial exceeded'), ('third_read', 2, 'GetEyeData_v2 exceeded'),
                                            ('Release', 5, 'Release exceeded'), ('crash', 0, 'exited during GetEyeData_v2')]:
                with self.subTest(fault=fault), patch.dict(os.environ, EYE_FIXATION_FAULT=fault), \
                        patch.object(validation, 'fixation_presenter') as presenter, \
                        patch.object(validation, 'measure', side_effect=one_sample), \
                        redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
                    baseline = {c.pid for c in multiprocessing.active_children()}
                    status = validation.main(['--backend', 'openvr', '--sdk-library', str(library),
                                              '--settle-seconds', '0', '--sdk-call-timeout', '1.5'])
                    report = json.loads(output.getvalue())
                    self.assertEqual(status, 1)
                    self.assertFalse(report['trial_complete'])
                    self.assertIn(reason, report['error'])
                    self.assertEqual([t['frame_sequence'] for t in report['targets']], list(range(1, finished + 1)))
                    self.assertTrue(report['sdk_library_sha256'])
                    if fault == 'Initial':
                        presenter.assert_not_called()
                    else:
                        presenter.return_value.__exit__.assert_called_once()
                    self.assertEqual({c.pid for c in multiprocessing.active_children()} - baseline, set())
                    with self.assertRaisesRegex(ValueError, 'Interrupted'):
                        compare(report, report)

    def test_sdk_fixation_discards_first_cached_frame_until_identity_changes(self):
        data = EyeDataV2()
        ticks = iter((0, 1, 2, 3, 4, 10))
        reads = iter(SimpleNamespace(identity=n, published_monotonic_ns=i, data=data)
                     for i, n in enumerate((9, 9, 10, 10), start=1))
        result = validation.measure((0, 0, 2), 1e-8, reads.__next__, discard_first=True,
                                    clock=ticks.__next__, sleep=lambda _: None)
        self.assertEqual(result['distinct_publications'], 1)

    def test_sdk_recovery_counts_new_records_and_excludes_prior_target_records(self):
        windows = (
            (10, 11, 11),                    # 10 may predate the first target.
            (None, None, 12, 12),            # One binocular frame after an outage.
            (None, 12, None, 13, 12, 13),    # The old record returns more than once.
            (13, None, 14, None, 14, 15),    # A recovered frame can itself be cached.
            (None, 10, 11, 12, 15),          # Only records seen under prior targets.
        )
        current = iter(windows)
        clock = [0]
        polls = None
        def present(*_):
            nonlocal polls
            polls = iter(next(current))
        def read():
            identity = next(polls, None)
            if identity is None:
                return None
            # Sequence can repeat. The SDK timestamp completes the frame identity.
            data = EyeDataV2(frame_sequence=1, timestamp=identity)
            for eye in (data.verbose.left, data.verbose.right):
                eye.validity = 3
                eye.direction.z = 1
            return SimpleNamespace(data=data, identity=(1, identity), published_monotonic_ns=clock[0])

        measure = validation.measure
        def sample(*args, **kwargs):
            return measure(*args, **kwargs, clock=lambda: clock[0],
                           sleep=lambda _: clock.__setitem__(0, clock[0] + 1_000_000))
        presenter = SimpleNamespace(present=present, wait=lambda _: None, clear=lambda: None)
        with patch.object(validation, 'measure', side_effect=sample):
            report = validation.measure_fixations(presenter, read, seconds=.006, settle_seconds=0, sdk_poll=True)
        for field in ('distinct_publications', 'binocular_samples'):
            self.assertEqual([row[field] for row in report['targets']], [1, 1, 1, 2, 0])
        self.assertEqual(report['targets'][1]['max_interval_without_observation_ms'], 4)

    def test_sdk_fixation_command_measures_five_targets_through_native_library(self):
        import hashlib
        import io
        import json
        import os
        import tempfile
        from contextlib import redirect_stdout, redirect_stderr
        from pathlib import Path
        from sranipal_linux.frames import publish
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        frame = EyeDataV2()
        for eye in (frame.verbose.left, frame.verbose.right):
            eye.direction.z = 1
            eye.validity = 3
        def next_frame(_):
            frame.frame_sequence += 1
            publish(frame)
        measure = validation.measure
        def sample(*args, **kwargs):
            start = validation.time.monotonic_ns()
            ticks = iter(start + offset for offset in (0, 1, 2, 3, 4, 60_000_000_000))
            return measure(*args, **kwargs, sleep=next_frame, clock=ticks.__next__)
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {'SRANIPAL_LINUX_FRAME_DIR': directory}), patch.object(
                validation, 'OpenVRCalibrationPresenter'), patch.object(
                validation, 'measure', side_effect=sample), patch('builtins.input', return_value=''), \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            publish(frame)
            result = validation.main(['--library', 'overlay', '--sdk-library', library,
                                      '--seconds', '60', '--sdk-from-openvr',
                                      '-1','0','0','0','0','1','0','0','0','0','-1','0'])
        self.assertEqual(result, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['sdk_library_sha256'], hashlib.sha256(Path(library).read_bytes()).hexdigest())
        self.assertEqual([t['binocular_samples'] for t in report['targets']], [3] * 5)

    def test_recovery_requires_observed_loss_after_acquisition(self):
        def frame(t, left_valid):
            data = EyeDataV2()
            for side, valid in ((data.verbose.left, left_valid), (data.verbose.right, True)):
                side.validity = 3 if valid else 0
                side.direction.z = 1
            return SimpleNamespace(identity=t, published_monotonic_ns=t*1_000_000, data=data)
        frames = iter((frame(1, False), frame(2, True), frame(3, False), None,
                       frame(3, False), frame(8, True), frame(9, False)))
        ticks = iter((0, 1, 2, 3, 4, 5, 8, 9, 11))
        result = validation.measure((0,0,2), .011, frames.__next__,
                                    clock=lambda: next(ticks)*1_000_000, sleep=lambda _: None)
        self.assertEqual(result['distinct_publications'], 5)
        self.assertEqual(result['max_interval_without_observation_ms'], 5.)
        self.assertEqual(result['eyes']['left']['tracking_continuity'], {
            'loss_events': 2, 'reacquisitions': 1, 'longest_observed_recovery_ms': 5.,
            'loss_pending_at_last_sample': True})
        for side in ('right', 'combined'):
            continuity = result['eyes'][side]['tracking_continuity']
            self.assertEqual(continuity['loss_events'], 0)
            self.assertIsNone(continuity['longest_observed_recovery_ms'])

    def test_empty_fixation_reports_whole_window_without_observations(self):
        ticks = iter((0, 1, 25_000_000))
        result = validation.measure((0,0,2), .025, lambda: None,
                                    clock=ticks.__next__, sleep=lambda _: None)
        self.assertEqual(result['distinct_publications'], 0)
        self.assertEqual(result['max_interval_without_observation_ms'], 25.)
        self.assertEqual((result['no_frame_episodes'], result['no_frame_polls']), (1, 1))
        self.assertEqual(result['eyes']['left']['tracking_continuity']['loss_events'], 0)

    def test_return_after_no_frame_does_not_inflate_fixation_jitter(self):
        def packet(sequence, axis):
            data = EyeDataV2(frame_sequence=sequence)
            for eye in (data.verbose.left, data.verbose.right, data.verbose.combined.eye):
                eye.validity = 3
                setattr(eye.direction, axis, 1.)
            return SimpleNamespace(identity=sequence, published_monotonic_ns=sequence, data=data)
        first = packet(1, 'z')
        samples = iter((first, None, None, first, packet(2, 'x'), packet(3, 'x'), None))
        clock = iter((0,1,2,3,4,5,6,7,10)).__next__
        result = validation.measure((0,0,2), 1e-8, samples.__next__, clock=clock, sleep=lambda _:None)
        self.assertEqual((result['no_frame_episodes'], result['no_frame_polls']), (2, 3))
        self.assertEqual(result['binocular_samples'], 3)
        for eye in result['eyes'].values():
            self.assertEqual(eye['consecutive_ray_pairs'], 1)
            self.assertEqual(eye['rms_sample_to_sample_deg'], 0)
            self.assertEqual(eye['tracking_continuity']['loss_events'], 0)

    def test_pupil_comparison_uses_independent_validity_and_finite_coordinates(self):
        frames = []
        for seq, (mask, diameter, x, y) in enumerate(((4, 3., 9., 9.), (16, 90., .25, .5),
                (20, -1., 1.5, .75), (20, float('nan'), .1, float('inf'))), 1):
            data = EyeDataV2()
            left = data.verbose.left
            left.validity = mask
            left.pupil_diameter_mm = diameter
            left.pupil_position.x, left.pupil_position.y = x, y
            frames.append(SimpleNamespace(identity=seq, published_monotonic_ns=seq, data=data))
        ticks = iter((0, 1, 2, 3, 4, 10))
        result = validation.measure((0,0,2), 1e-8, iter(frames).__next__,
                                    clock=ticks.__next__, sleep=lambda _: None)
        self.assertEqual(result['binocular_samples'], 0)
        self.assertEqual(result['pupils_by_eye']['left'], {
            'diameter_validity_samples':3, 'finite_diameter_samples':2, 'median_diameter_mm':1.,
            'diameter_range_mm':[-1.,3.], 'nonpositive_diameter_samples':1,
            'position_validity_samples':3, 'finite_position_samples':2,
            'median_sensor_position_xy':[.875,.625], 'outside_unit_square_samples':1})
        self.assertIsNone(result['pupils_by_eye']['right']['median_diameter_mm'])
