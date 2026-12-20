import unittest
from sranipal_linux.eye_status import EyeStatusHistory,EyeStatusScheduler

class EyeStatusHistoryTests(unittest.TestCase):
    def test_float32_thresholds_wrap_and_slot_15_exclusion(self):
        history=EyeStatusHistory([0]*16,[0]*16,index=14)
        history.record(.4,.6)
        self.assertEqual(history.index,15)
        self.assertEqual((history.histories[0][15],history.histories[1][15]),(0,1))
        self.assertEqual(history.evaluate(),0)
        history.record(0,1)
        self.assertEqual(history.index,0)
        self.assertEqual((history.histories[0][0],history.histories[1][0]),(-1,1))

    def test_invalid_sample_does_not_change_history(self):
        history=EyeStatusHistory([0]*16,[0]*16,index=2);before=history.histories
        for value in (True,float('nan'),float('inf'),'bad'):
            with self.subTest(value=value),self.assertRaises(ValueError):history.record(.5,value)
            self.assertEqual(history.index,2);self.assertEqual(history.histories,before)

    def test_sustained_history_changes_evaluation(self):
        history=EyeStatusHistory([1]*16,[-1]*16,index=5)
        self.assertEqual(history.evaluate(),1)
        history=EyeStatusHistory([-1]*16,[-1]*16,index=5)
        self.assertEqual(history.evaluate(),0)

    def test_scheduler_strict_interval_failure_retry_and_success_time(self):
        history=EyeStatusHistory.fresh_process();schedule=EyeStatusScheduler(history)
        self.assertEqual((history.index,history.histories), (0,((0,)*16,(0,)*16)))
        self.assertIsNone(schedule.attempt(1_000_000_000))
        self.assertEqual(schedule.attempt(1_000_000_001),0)
        with self.assertRaises(RuntimeError):schedule.attempt(1_100_000_000)
        self.assertFalse(schedule.complete(7))
        self.assertEqual(schedule.attempt(1_100_000_000),0)
        with self.assertRaises(ValueError):schedule.complete(0)
        self.assertTrue(schedule.complete(0,completed_ns=1_100_000_100))
        self.assertIsNone(schedule.attempt(2_100_000_100))
        self.assertEqual(schedule.attempt(2_100_000_101),0)

    def test_scheduler_rejects_invalid_timestamps_and_orphan_completion(self):
        schedule=EyeStatusScheduler(EyeStatusHistory.fresh_process())
        for value in (-1,True,1.5,1<<63,None):
            with self.subTest(value=value),self.assertRaises(ValueError):schedule.attempt(value)
        with self.assertRaises(RuntimeError):schedule.complete(0,completed_ns=1)

    def test_scheduler_constructs_due_report_without_io(self):
        from sranipal_linux.eye_hid import build_tracking_status
        schedule=EyeStatusScheduler(EyeStatusHistory.fresh_process())
        self.assertIsNone(schedule.attempt_report(1_000_000_000))
        self.assertEqual(schedule.attempt_report(1_000_000_001),build_tracking_status(0))
        self.assertEqual(schedule.pending,0)
        self.assertTrue(schedule.complete(0,completed_ns=1_000_000_100))
