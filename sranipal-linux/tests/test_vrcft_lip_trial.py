import importlib.util
import struct
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sranipal_linux.frames import EyeDataV2, LipWire
from sranipal_linux.lip_shapes import LipShapeV2

path = Path(__file__).resolve().parents[1] / 'tools/vrcft_eye_trial.py'
spec = importlib.util.spec_from_file_location('vrcft_trial', path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ModuleLipTrialTests(unittest.TestCase):
    def test_module_winks_require_fresh_matching_values_and_valid_opposite_openness(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory,'VRCFaceTracking.ModuleProcess').touch()
            probe = module.ModuleEyeTrial(path, directory)
        frame = EyeDataV2()
        body = bytearray(424)
        left, right = frame.verbose.left, frame.verbose.right
        for lvalue, rvalue, validity in ((0., 1., 8), (1., 0., 8),
                                         (0., 0., 8), (0., 1., 0)):
            left.validity = 8
            right.validity = validity
            left.openness, right.openness = lvalue, rvalue
            probe.observe(SimpleNamespace(data=frame, published_monotonic_ns=100))
            struct.pack_into('<8f',body,12,*probe.sdk_values(frame))
            probe.match_update(body)
        self.assertEqual(probe.report()['matched_wink_updates'],{'left':1,'right':1})
        self.assertEqual(probe.matches,0)  # No valid gaze is needed for eyelids.
        left.openness, right.openness, right.validity = .2, .9, 8
        struct.pack_into('<8f',body,12,*probe.sdk_values(frame))
        probe.match_update(body)  # Never published by the SDK.
        probe.expire_samples(101)
        left.openness, right.openness = 0., 1.
        struct.pack_into('<8f',body,12,*probe.sdk_values(frame))
        probe.match_update(body)  # Previously published, now expired.
        self.assertEqual(probe.wink_updates,{'left':1,'right':1})

    def test_module_half_open_counts_require_recent_matching_sdk_values(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory,'VRCFaceTracking.ModuleProcess').touch()
            probe = module.ModuleEyeTrial(path, directory)
        frame = EyeDataV2()
        # Gaze need not be valid while eyelids partially obscure the pupils.
        for eye in (frame.verbose.left, frame.verbose.right):
            eye.validity=8; eye.openness=.5
        sample = SimpleNamespace(data=frame, published_monotonic_ns=100)
        probe.observe(sample)
        body=bytearray(424)
        struct.pack_into('<8f',body,12,*probe.sdk_values(frame))
        probe.match_update(body)
        self.assertEqual(probe.report()['matched_intermediate_openness_updates'],{'left':1,'right':1})
        self.assertEqual(probe.matches,0)
        struct.pack_into('<f',body,24,.6)  # Not supplied by the SDK producer.
        probe.match_update(body)
        self.assertEqual(probe.intermediate_openness,{'left':1,'right':1})
        struct.pack_into('<8f',body,12,*probe.sdk_values(frame))
        probe.expire_samples(101)
        probe.match_update(body)
        self.assertEqual(probe.intermediate_openness,{'left':1,'right':1})

    def test_joint_report_distinguishes_unavailable_gaze_from_unobserved_sdk_values(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory,'VRCFaceTracking.ModuleProcess').touch()
            trial = module.CombinedModuleTrial(path, directory)
        empty = trial.report()
        self.assertTrue(all(value is None for value in empty['joint_observation_timing'].values()))
        body = bytearray(424)
        missing = module._INVALID
        eye, lip = EyeDataV2(), LipWire()
        eye.verbose.right.validity = eye.verbose.left.validity = 14
        for kind,data in (('eye',eye),('lip',lip)):
            trial.observe(SimpleNamespace(kind=kind,data=data,published_monotonic_ns=0))
        cases = ((0,0,0,.5), (1,0,0,0), (2,missing,0,0), (3,0,missing,missing),
                 (4,missing,missing,0), (5,0,0,0), (8,0,0,.5))
        for seconds,left,right,jaw in cases:
            struct.pack_into('<f',body,12,left)
            struct.pack_into('<f',body,28,right)
            struct.pack_into('<f',body,156,jaw)
            with patch.object(module.time,'monotonic_ns',return_value=seconds*10**9):
                trial.match_update(body)
        report = trial.report()
        self.assertEqual(report['matching_joint_updates'],2)
        self.assertEqual(report['valid_jaw_updates'],6)
        self.assertEqual(report['usable_binocular_and_jaw_updates'],4)
        self.assertEqual(report['gaze_availability_updates'],dict(both=4,left_only=1,right_only=1,neither=1))
        self.assertEqual(report['recent_sdk_value_matches'],dict(both=2,eye_only=2,lip_only=2,neither=1))
        self.assertEqual(report['joint_observation_timing'],dict(first_to_last_update_seconds=8.,
            seconds_before_first_match=1.,longest_seconds_between_matches=4.,seconds_after_last_match=3.))

    def test_combined_trial_requires_fresh_eye_and_lip_on_one_update(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory,'VRCFaceTracking.ModuleProcess').touch()
            trial = module.CombinedModuleTrial(path, directory)
        trial.initialized = trial.teardown = True
        eye,lip = EyeDataV2(),LipWire()
        eye.verbose.left.validity = eye.verbose.right.validity = 14
        body = bytearray(424)
        def sample(gaze,jaw):
            for side in (eye.verbose.left,eye.verbose.right):
                side.direction.x = gaze
            lip.weights[LipShapeV2.JawOpen] = jaw
            now = time.monotonic_ns()
            trial.observe(SimpleNamespace(kind='eye',data=eye,published_monotonic_ns=now))
            trial.observe(SimpleNamespace(kind='lip',data=lip,published_monotonic_ns=now))
            struct.pack_into('<8f',body,12,-gaze,0,0,0,-gaze,0,0,0)
            struct.pack_into('<f',body,156,jaw)
        sample(.25,.2)
        trial.match_update(body)
        self.assertEqual(trial.matches,1)
        trial.first_match_ns -= 2_000_000_000
        sample(.75,.2)
        trial.match_update(body)
        self.assertFalse(trial.report()['passed'])
        struct.pack_into('<f',body,156,.9)  # Eye still matches. This lip frame was never observed.
        trial.match_update(body)
        self.assertEqual(trial.matches,2)
        sample(.75,.8)
        trial.expire_samples(time.monotonic_ns()+1_000_000)
        trial.observe(SimpleNamespace(kind='lip',data=lip,published_monotonic_ns=time.monotonic_ns()))
        trial.match_update(body)
        self.assertEqual(trial.matches,2)
        sample(.75,.8)
        trial.match_update(body)
        self.assertTrue(trial.report()['passed'])

    def test_facial_projection_preserves_sides_unclamped_mixes_and_float32_rounding(self):
        frame = LipWire()
        w = frame.weights
        w[LipShapeV2.MouthLowerOverturn], w[LipShapeV2.MouthUpperOverturn] = .125, .75
        w[LipShapeV2.MouthSadLeft], w[LipShapeV2.MouthSadRight] = 0., 1.
        w[LipShapeV2.MouthSmileLeft], w[LipShapeV2.MouthSmileRight] = .25, .875
        w[LipShapeV2.MouthUpperUpRight], w[LipShapeV2.MouthUpperUpLeft] = .1, 1.
        w[LipShapeV2.MouthLowerDownRight], w[LipShapeV2.MouthLowerDownLeft] = .625, 0.
        w[LipShapeV2.MouthLowerOverlay], w[LipShapeV2.MouthUpperInside] = .25, .75
        w[LipShapeV2.JawOpen], w[LipShapeV2.MouthApeShape] = .875, .75
        # The exact sum is halfway between binary32 values; ties round to even.
        w[LipShapeV2.TongueLongStep1], w[LipShapeV2.TongueLongStep2] = 1., 2**-24
        trial = module.ModuleLipTrial
        values = {name: v for (name, _), v in zip(trial.shapes, trial.sdk_values(frame))}
        self.assertEqual(list(values)[:8], ['JawOpen', 'JawRight', 'JawLeft', 'JawForward',
                                            'MouthClosed', 'CheekPuffRight', 'CheekPuffLeft', 'TongueOut'])
        self.assertEqual(len(values), 51)
        self.assertEqual(len({index for _, index in trial.shapes}), 51)
        expected = {
            'LipFunnelUpperLeft': .75, 'LipFunnelUpperRight': .75,
            'LipFunnelLowerLeft': .125, 'LipFunnelLowerRight': .125,
            'MouthStretchLeft': 0., 'MouthStretchRight': 1.,
            'MouthDimpleLeft': .25, 'MouthDimpleRight': .875,
            'JawOpen': 1.625, 'TongueOut': .5,
            'MouthUpperUpRight': -0.6499999761581421, 'MouthUpperDeepenRight': -0.6499999761581421,
            'MouthUpperUpLeft': .25, 'MouthUpperDeepenLeft': .25,
            'MouthLowerDownRight': .5, 'MouthLowerDownLeft': -.125, 'MouthRaiserUpper': -.5,
        }
        self.assertEqual({name: values[name] for name in expected}, expected)

    def test_lip_only_handshake_and_recent_matching_movement(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory)/'VRCFaceTracking.ModuleProcess'
            executable.touch()
            probe = module.ModuleLipTrial(path, directory)
        probe.parent = Mock()
        probe.peer = ('127.0.0.1', 54321)
        probe.child = Mock()
        probe.child.poll.return_value = None

        def receive(kind, payload):
            packet = module._header(kind) + payload
            probe.parent.recvfrom.side_effect = [(packet,probe.peer),BlockingIOError()]
            probe.poll()

        receive(module.SUPPORTED_REPLY,b'\x03')
        probe.parent.sendto.assert_called_with(module._header(module.INIT)+b'\x02',probe.peer)
        receive(module.PARTIAL,bytes(8)+module._header(module.INIT_REPLY)+b'\x02')
        sent = [call.args[0] for call in probe.parent.sendto.call_args_list]
        self.assertIn(module._header(module.STATUS) + struct.pack('<I2B',1,0,1),sent)
        self.assertTrue(probe.initialized)
        probe.teardown = True

        frame = LipWire()
        w = frame.weights
        w[LipShapeV2.JawOpen],w[LipShapeV2.MouthApeShape] = .1,.2
        w[LipShapeV2.JawRight],w[LipShapeV2.JawLeft],w[LipShapeV2.JawForward] = .375,.5,.625
        w[LipShapeV2.CheekPuffRight],w[LipShapeV2.CheekPuffLeft] = .25,.75
        w[LipShapeV2.TongueLongStep1],w[LipShapeV2.TongueLongStep2] = .7,.2
        body = bytearray(424)
        struct.pack_into('<I',body,0,420)
        # VRCFT 6 returns JawOpen, Right, Left, Forward contiguously at byte 156.
        struct.pack_into('<4f',body,156,w[3]+w[4],w[0],w[1],w[2])
        struct.pack_into('<f',body,184,w[4])
        struct.pack_into('<2f',body,140,w[16],w[17])
        struct.pack_into('<f',body,356,(w[26]+w[32])/2)

        sample = SimpleNamespace(data=frame, published_monotonic_ns=time.monotonic_ns()-1_000_000_000)
        probe.observe(sample)
        receive(module.UPDATE_REPLY,body)
        self.assertEqual(probe.matches,0)
        sample.published_monotonic_ns = time.monotonic_ns()
        probe.observe(sample)
        for name, slot in probe.shapes:
            with self.subTest(corrupted_shape=name):
                mismatch = bytearray(body)
                struct.pack_into('<f', mismatch, 68 + 4*slot, .875)
                receive(module.UPDATE_REPLY, mismatch)
                self.assertEqual(probe.matches, 0)
        for _ in range(2):
            receive(module.UPDATE_REPLY,body)
        self.assertEqual(probe.matches,2)
        self.assertFalse(probe.report()['passed'])

        w[LipShapeV2.JawOpen] = .75
        struct.pack_into('<f',body,156,w[3]+w[4])
        probe.observe(sample)
        receive(module.UPDATE_REPLY,body)
        report = probe.report()
        self.assertTrue(report['passed'])
        self.assertEqual(report['matching_facial_updates'],3)
        self.assertAlmostEqual(report['matched_jaw_open_span'],.65)
        self.assertIn('TongueOut',report['compared_shapes'])
