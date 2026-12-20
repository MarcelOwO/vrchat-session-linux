import copy
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from sranipal_linux.frames import EyeDataV2
from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS, UNITY_TO_OPENVR_AXES
from sranipal_linux.gaze_validation import measure, transform
from sranipal_linux.gaze_comparison import compare, main


def fixation(directions, sequences, valid):
    frames = []
    for i,(direction, sequence, usable) in enumerate(zip(directions,sequences,valid),1):
        data = EyeDataV2()
        data.frame_sequence = sequence
        for eye in (data.verbose.left, data.verbose.right, data.verbose.combined.eye):
            eye.validity = 3 if usable else 0
            eye.direction.x,eye.direction.z = direction
        frames.append(SimpleNamespace(data=data, identity=i, published_monotonic_ns=i))
    ticks = iter([0,*range(1,len(frames)+1),1000])
    return measure((0,0,1),1e-6,iter(frames).__next__,clock=ticks.__next__,sleep=lambda _:None)


class GazeComparisonTests(unittest.TestCase):
    def test_per_eye_pupils_and_recovery_with_older_reference_reports(self):
        target = fixation([(0,1)]*3, [1,2,3], [True,False,True])
        target.update(sdk_target_m=[0,0,2], openvr_target_m=[0,0,-2])
        original = dict(targets=[target]*5, seconds_per_target=1., sample_time_source='SDK poll return',
                        sdk_from_openvr=[[1,0,0,0],[0,1,0,0],[0,0,1,0]])
        candidate = copy.deepcopy(original)
        target['pupils_by_eye']['left'].update(diameter_validity_samples=3, median_diameter_mm=4.5,
                                               position_validity_samples=2, median_sensor_position_xy=[.25,.875])
        changed = candidate['targets'][0]
        changed['pupils_by_eye']['left'].update(diameter_validity_samples=1, median_diameter_mm=4.75,
                                                position_validity_samples=1, median_sensor_position_xy=[.75,.375])
        changed['eyes']['left']['tracking_continuity']['longest_observed_recovery_ms'] = 7.5
        comparison = compare(original, candidate)['targets'][0]['eyes']
        left = comparison['left']['pupil']
        self.assertEqual(left['median_diameter_mm']['candidate_minus_reference'], .25)
        self.assertEqual(left['median_sensor_x']['candidate_minus_reference'], .5)
        self.assertEqual(left['median_sensor_y']['candidate_minus_reference'], -.5)
        self.assertAlmostEqual(left['diameter_valid_fraction']['candidate_minus_reference'], -2/3)
        self.assertAlmostEqual(left['position_valid_fraction']['candidate_minus_reference'], -1/3)
        self.assertIsNone(comparison['right']['pupil']['median_diameter_mm']['candidate_minus_reference'])
        self.assertNotIn('pupil', comparison['combined'])
        self.assertEqual(comparison['left']['tracking_continuity']['longest_observed_recovery_ms']['candidate'], 7.5)
        del target['pupils_by_eye'], target['eyes']['left']['tracking_continuity'], target['no_frame_episodes']
        old = compare(original, candidate)['targets'][0]
        self.assertIsNone(old['no_frame_episodes']['candidate_minus_reference'])
        self.assertIsNone(old['eyes']['left']['pupil']['median_diameter_mm']['reference'])
        self.assertIsNone(old['eyes']['left']['tracking_continuity']['loss_events']['reference'])
    def test_target_excursions_recover_scaled_frozen_and_reversed_rays(self):
        axes = [[1,0,0,0], [0,1,0,0], [0,0,1,0]]

        def capture(gains):
            targets = []
            for point in WINDOWS_FIVE_TARGETS:
                pos = transform(point, UNITY_TO_OPENVR_AXES)
                frame = EyeDataV2()
                for eye, gain, origin in zip((frame.verbose.left, frame.verbose.right, frame.verbose.combined.eye),
                                             gains, (-32, 32, 0)):
                    eye.validity = 3
                    eye.origin_mm.x = origin
                    x, y, z = pos[0] - origin / 1000, pos[1], pos[2]
                    yaw = gain * math.atan2(x, -z)
                    pitch = gain * math.atan2(y, math.hypot(x, z))
                    eye.direction.x = math.sin(yaw) * math.cos(pitch)
                    eye.direction.y = math.sin(pitch)
                    eye.direction.z = -math.cos(yaw) * math.cos(pitch)
                tick = iter((0, 1, 1000))
                packet = SimpleNamespace(data=frame, identity=1, published_monotonic_ns=1)
                row = measure(pos, 1e-6, lambda: packet, sdk_from_openvr=axes,
                              clock=tick.__next__, sleep=lambda _: None)
                targets.append(dict(row, openvr_target_m=list(pos), sdk_target_m=list(pos)))
            return dict(targets=targets, sdk_from_openvr=axes, seconds_per_target=1e-6,
                        sample_time_source='SDK poll return')

        reference = capture((1, 1, 1))
        candidate = capture((.5, 0, -1))
        pairs = compare(reference, candidate)['target_excursions']
        self.assertEqual([(p['from_target'], p['to_target'], p['axis']) for p in pairs],
                         [(4,2,'yaw'), (3,5,'yaw'), (3,4,'pitch'), (5,2,'pitch')])
        for pair in pairs:
            for side, expected in (('left', .5), ('right', 0), ('combined', -1)):
                metrics = pair['eyes'][side]
                self.assertGreater(metrics['target_excursion_deg']['reference'], 10)
                self.assertAlmostEqual(metrics['gain']['reference'], 1, places=5)
                self.assertAlmostEqual(metrics['gain']['candidate'], expected, places=5)

        del candidate['targets'][3]['eyes']['left']['median_angles_deg']
        pair = compare(reference, candidate)['target_excursions'][0]
        self.assertIsNone(pair['eyes']['left']['gain']['candidate_minus_reference'])
        self.assertEqual(pair['eyes']['right']['gain']['candidate'], 0)

    def test_ray_models_must_match_and_legacy_reports_still_compare(self):
        from sranipal_linux.dashboard_gaze import DASHBOARD_RAY_MODEL, SDK_DIRECTION_FROM_OPENVR, SDK_ORIGIN_FROM_OPENVR
        target = dict(fixation([(0,1)],[1],[True]), openvr_target_m=[0,0,-1],sdk_target_m=[0,0,1])
        old = dict(sdk_from_openvr=SDK_ORIGIN_FROM_OPENVR,seconds_per_target=2,targets=[target]*5,
                   sample_time_source='Linux frame publication')
        custom = dict(old, ray_model='single-rigid-map',sdk_direction_from_openvr=[r[:3] for r in SDK_ORIGIN_FROM_OPENVR])
        self.assertEqual(compare(old,custom)['ray_model'],'single-rigid-map')
        dashboard = dict(old, ray_model=DASHBOARD_RAY_MODEL,sdk_direction_from_openvr=SDK_DIRECTION_FROM_OPENVR)
        self.assertEqual(compare(dashboard,dashboard)['ray_model'],DASHBOARD_RAY_MODEL)
        self.assertEqual(compare(dashboard,dict(dashboard,settle_seconds=2))['settle_seconds'],[None,2])
        with self.assertRaisesRegex(ValueError,'different coordinate transforms'):
            compare(old,dashboard)
        for change, error in (({'ray_model':'other'}, 'Unknown fixation ray model'),
                              ({'sdk_direction_from_openvr':None}, 'Invalid fixation direction axes'),
                              ({'sdk_direction_from_openvr':custom['sdk_direction_from_openvr']}, 'Invalid fixation direction axes'),
                              ({'settle_seconds':-1}, 'Invalid settling interval')):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError,error):
                compare(dashboard,dict(dashboard,**change))

    def test_precision_excludes_dropped_and_invalid_pairs_and_accepts_signed_wrap(self):
        result = fixation([(0,1),(1,0),(0,1),(1,0),(0,1),(0,1)],
                          [2147483647,-2147483648,-2147483646,-2147483645,-2147483644,-2147483643],
                          [True,True,True,False,True,True])
        for eye in result['eyes'].values():
            self.assertEqual(eye['consecutive_ray_pairs'],2)
            self.assertAlmostEqual(eye['rms_sample_to_sample_deg'],90/(2**.5))

    def test_cross_platform_reports_pair_by_target_and_preserve_missing_precision(self):
        target = fixation([(0,1),(1,0)],[1,2],[True,True])
        reference = {'sdk_from_openvr': [[1,0,0,0],[0,1,0,0],[0,0,1,0]], 'seconds_per_target':1,
                     'sample_time_source':'SDK poll return','targets':[]}
        for i in range(5):
            reference['targets'].append(dict(copy.deepcopy(target),openvr_target_m=[i,0,-1],sdk_target_m=[i,0,1]))
        candidate = copy.deepcopy(reference)
        candidate['sample_time_source'] = 'Linux frame publication'
        a, b = [r['targets'][0]['eyes']['left'] for r in (reference,candidate)]
        a['median_horizontal_error_deg'], b['median_horizontal_error_deg'] = 179., -179.
        del a['rms_sample_to_sample_deg'], a['consecutive_ray_pairs']
        candidate['targets'][0]['binocular_samples'] = 0
        with tempfile.TemporaryDirectory() as tmp:
            first, second = (Path(tmp)/name for name in ('windows.json','linux.json'))
            first.write_text(json.dumps(reference),encoding='utf-16')
            second.write_text(json.dumps(candidate))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([str(first),str(second)]),2)
            row = json.loads(output.getvalue())['targets'][0]
            self.assertEqual(row['binocular_fraction']['candidate_minus_reference'],-1)
            metrics = row['eyes']['left']
            self.assertEqual(metrics['median_horizontal_error_deg']['candidate_minus_reference'],2)
            self.assertIsNone(metrics['rms_sample_to_sample_deg']['candidate_minus_reference'])
            self.assertEqual(metrics['consecutive_ray_pairs'],[None,1])
            candidate['targets'].reverse()
            second.write_text(json.dumps(candidate))
            with redirect_stderr(io.StringIO()):
                self.assertEqual(main([str(first),str(second)]),1)
        for key, value in (('seconds_per_target',2),('sdk_from_openvr',[[1,0,0,1],[0,1,0,0],[0,0,1,0]])):
            changed = dict(reference, **{key:value})
            with self.assertRaisesRegex(ValueError,'different coordinate transforms or observation durations'):
                compare(reference,changed)
