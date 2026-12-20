import struct
import unittest
from sranipal_linux.eye_mailbox import HtcMeasurementMailbox
from sranipal_linux.eye_measurements import HtcCallbackSample

def record(sequence):
    data=bytearray(252);struct.pack_into('<I',data,0x10,sequence);return bytes(data)

class MailboxTests(unittest.TestCase):
    def test_calibration_heuristic_reads_latest_staged_slot(self):
        box=HtcMeasurementMailbox()
        self.assertTrue(box.is_user_calibration_needed())
        data=bytearray(200);struct.pack_into('<f',data,0x5c,.5)
        box.staged[2]=HtcCallbackSample(0,0,bytes(data));box.latest_index=2
        self.assertFalse(box.is_user_calibration_needed())
        box.latest_index=1
        self.assertTrue(box.is_user_calibration_needed())

    def test_calibration_heuristic_uses_strict_float32_bounds(self):
        box=HtcMeasurementMailbox()
        for left,right,needed in ((.35,.65,True),(.5,0,False),(float('nan'),.5,False),
                                  (float('nan'),float('inf'),True)):
            data=bytearray(200);struct.pack_into('<f',data,0x2c,left);struct.pack_into('<f',data,0x5c,right)
            box.staged[0]=HtcCallbackSample(0,0,bytes(data))
            self.assertEqual(box.is_user_calibration_needed(),needed)

    def test_latest_sample_is_staged_and_consumed_once(self):
        box=HtcMeasurementMailbox()
        self.assertEqual(box.consume(),(13,None))
        for sequence in range(20):box.callback(record(sequence))
        self.assertTrue(box.worker_step())
        status,sample=box.consume()
        self.assertEqual((status,sample.source_frame),(0,19))
        self.assertEqual(box.consume(),(13,None))

    def test_unread_staged_sample_is_preserved_and_notification_is_cleared(self):
        box=HtcMeasurementMailbox()
        box.callback(record(1));box.worker_step()
        box.callback(record(2));self.assertFalse(box.worker_step())
        self.assertEqual(box.consume()[1].source_frame,1)
        self.assertFalse(box.worker_step())
        box.callback(record(3));self.assertTrue(box.worker_step())
        self.assertEqual(box.consume()[1].source_frame,3)

    def test_stop_rejects_consumption_without_destroying_staged_sample(self):
        box=HtcMeasurementMailbox();box.callback(record(1));box.worker_step()
        box.stopped=True
        self.assertEqual(box.consume(),(1031,None))
        box.stopped=False
        self.assertEqual(box.consume()[1].source_frame,1)
