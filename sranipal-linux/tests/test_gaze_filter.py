import unittest
from sranipal_linux.frames import Verbose
from sranipal_linux.gaze_filter import GazeOneEuro,GazeSmoother,GazeSensitivity

class GazeFilterTests(unittest.TestCase):
    def test_shared_getter_and_independent_camera_histories(self):
        import struct
        setting = GazeSensitivity()
        first = GazeSmoother(setting)
        first.set_sensitivity(.375)
        sample = Verbose()
        first.apply(sample, 0.)
        second = GazeSmoother(setting)
        self.assertEqual(second.sensitivity,.375)
        self.assertFalse(second.enabled)
        self.assertTrue(all(f.beta == .375 and not f.signal.initialized for f in second.filters))
        second.set_sensitivity(.5)
        self.assertEqual(first.sensitivity,.5)
        self.assertTrue(all(f.beta == .375 and f.signal.initialized for f in first.filters))
        first.set_sensitivity(.5)
        first.apply(sample, 0.)
        first.set_sensitivity(.5)
        self.assertTrue(all(f.beta == .5 and not f.signal.initialized for f in first.filters))
        nan = struct.unpack('<d',bytes.fromhex('420000000000f87f'))[0]
        first.set_sensitivity(nan)
        third = GazeSmoother(setting)
        self.assertFalse(third.enabled)
        for tick in (0., .01, .02):
            sample.left.direction.x = tick * 10
            self.assertEqual(bytes(third.apply(sample,tick)),bytes(sample))
        self.assertEqual(struct.pack('<d',second.sensitivity),struct.pack('<d',nan))
        third.set_sensitivity(.25)
        self.assertEqual(bytes(third.apply(sample,.03)),bytes(sample))

    def test_scalar_first_sample_and_motion_are_smoothed(self):
        filt=GazeOneEuro(sensitivity=.007)
        self.assertEqual(filt.step(2.,1.),2.)
        self.assertTrue(2.<filt.step(4.,1.01)<4.)
        before=(filt.frequency,filt.last_time,filt.signal.value)
        with self.assertRaises(ValueError):filt.step(1.,0.)
        self.assertEqual((filt.frequency,filt.last_time,filt.signal.value),before)

    def test_six_vectors_are_filtered_and_bypass_preserves_every_byte(self):
        gaze=Verbose();gaze.left.origin_mm.x=1;gaze.right.direction.z=1
        gaze.left.openness=.7;gaze.combined.convergence_valid=1;gaze.combined.convergence_mm=30
        smoother=GazeSmoother();bypass=smoother.apply(gaze,1.)
        self.assertEqual(bytes(bypass),bytes(gaze))
        smoother.set_sensitivity(.007);first=smoother.apply(gaze,2.)
        self.assertEqual(bytes(first),bytes(gaze))
        changed=Verbose.from_buffer_copy(bytes(gaze));changed.left.origin_mm.x=3;changed.right.direction.z=3
        result=smoother.apply(changed,2.01)
        self.assertTrue(1<result.left.origin_mm.x<3)
        self.assertTrue(1<result.right.direction.z<3)
        self.assertEqual(result.left.openness,changed.left.openness)
        self.assertEqual(result.combined.convergence_mm,30)
        smoother.set_sensitivity(1.)
        self.assertEqual(bytes(smoother.apply(changed,2.02)),bytes(changed))
        smoother.set_sensitivity(.1)
        self.assertEqual(bytes(smoother.apply(changed,3.)),bytes(changed))

    def test_invalid_inputs_do_not_advance_filter_history(self):
        smoother=GazeSmoother();smoother.set_sensitivity(.3)
        frame=Verbose();smoother.apply(frame,10.)
        states=[(f.last_time,f.signal.value) for f in smoother.filters]
        frame.right.origin_mm.z=float('nan')
        with self.assertRaises(ValueError):smoother.apply(frame,11.)
        with self.assertRaises(ValueError):smoother.set_sensitivity(2.)
        self.assertEqual(states,[(f.last_time,f.signal.value) for f in smoother.filters])
