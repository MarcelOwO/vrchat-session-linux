import math
import unittest
from sranipal_linux.calibration import CalibrationSession,CalibrationState,CalibrationReply,CalibrationError
from sranipal_linux.tobii_commands import calibration_point,calibration_start,calibration_apply,lens_configuration

class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.now=0.0
        self.session=CalibrationSession(clock=lambda:self.now,timeout=5)

    def reply(self,command,status=0):
        body=b'\x02\0\0\0\x04\0\0\0\x03' if command.opcode==1071 else b''
        return CalibrationReply(command.message_id,command.opcode,status,body)

    def test_lifecycle_advances_only_on_matching_acknowledgments(self):
        s=self.session
        start=s.start()
        self.assertEqual(s.state,CalibrationState.WAITING)
        with self.assertRaises(CalibrationError):s.collect((0,0,1))
        with self.assertRaises(CalibrationError):s.accept(CalibrationReply(start.message_id+1,start.opcode,0))
        self.assertTrue(s.accept(self.reply(start)))
        for command in (s.collect((0,0,1)),):self.assertTrue(s.accept(self.reply(command)))
        compute=s.compute(per_eye_results=True)
        self.assertTrue(s.accept(self.reply(compute)))
        self.assertEqual(s.state,CalibrationState.ACTIVE)
        stop=s.stop()
        self.assertTrue(s.accept(self.reply(stop)))
        self.assertEqual(s.state,CalibrationState.IDLE)

    def test_device_rejection_restores_prior_host_state(self):
        s=self.session
        self.assertFalse(s.accept(self.reply(s.start(),status=4)))
        self.assertEqual(s.state,CalibrationState.IDLE)
        self.assertTrue(s.accept(self.reply(s.start())))
        self.assertFalse(s.accept(self.reply(s.stop(),status=9)))
        self.assertEqual(s.state,CalibrationState.ACTIVE)

    def test_timeout_does_not_guess_device_state_or_reuse_stale_reply(self):
        s=self.session
        first=s.start()
        self.now=5
        self.assertTrue(s.expire())
        self.assertEqual(s.state,CalibrationState.UNCERTAIN)
        with self.assertRaises(CalibrationError):s.start()
        with self.assertRaises(CalibrationError):s.accept(self.reply(first))
        s.reconcile(device_calibration_active=True)
        stop=s.stop()
        self.assertNotEqual(first.message_id,stop.message_id)
        self.assertTrue(s.accept(self.reply(stop)))

    def test_persistence_commands_are_not_allowed_during_collection(self):
        s=self.session
        command=s.apply(b'calibration data')
        self.assertTrue(s.accept(self.reply(command)))
        self.assertTrue(s.accept(self.reply(s.start())))
        for action in (s.retrieve,lambda:s.apply(b'calibration data'),lambda:s.set_lens_configuration((0,0,0),(0,0,0))):
            with self.assertRaises(CalibrationError):action()
        s.disconnect()
        self.assertEqual(s.generation,1)
        with self.assertRaises(CalibrationError):s.start()

    def test_clear_requires_active_calibration(self):
        s=self.session
        with self.assertRaises(CalibrationError):s.clear()
        self.assertTrue(s.accept(self.reply(s.start())))
        clear=s.clear();self.assertEqual(clear.opcode,1060)
        self.assertTrue(s.accept(self.reply(clear)));self.assertEqual(s.state,CalibrationState.ACTIVE)

    def test_lens_vectors_validate_before_sending_and_require_ack(self):
        s=self.session
        for first,second in (((0,1),(1,2,3)),((0,1,2),(1,float('nan'),3)),((True,1,2),(1,2,3))):
            with self.assertRaises(ValueError):s.set_lens_configuration(first,second)
            self.assertIsNone(s.pending)
        command=s.set_lens_configuration((1,2,3),(4,5,6))
        self.assertEqual(command.opcode,1470);self.assertEqual(s.state,CalibrationState.WAITING)
        self.assertTrue(s.accept(self.reply(command)));self.assertEqual(s.state,CalibrationState.IDLE)
        self.assertEqual(command.encode(),lens_configuration(command.message_id,(1,2,3),(4,5,6)).encode())

    def test_bad_points_never_advance_state(self):
        s=self.session
        self.assertTrue(s.accept(self.reply(s.start())))
        for point in ((math.nan,0,1),(0,0,math.inf),(2**21,0,1),(True,0,1),(0,)):
            with self.assertRaises(ValueError):s.collect(point)
            self.assertIsNone(s.pending)
            self.assertEqual(s.state,CalibrationState.ACTIVE)
        for identity in (0,True,-1,2**32):
            with self.assertRaises(ValueError):calibration_start(identity).encode()
        with self.assertRaises(ValueError):calibration_apply(1,b'')

    def test_wire_empty_payload_omits_prefix_but_point_includes_it(self):
        self.assertEqual(len(calibration_start(1).encode()),24)
        command=calibration_point(2,(1,-1,0),eyes=3).encode()
        self.assertEqual(command[24:26],b'\0\0')
        self.assertEqual(len(command),26+3*13+9)
