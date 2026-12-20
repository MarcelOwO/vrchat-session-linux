import unittest
from sranipal_linux.time_sync import TimeSyncEstimator,sample_ctrl1_clock,legacy_clock_request,parse_legacy_clock_response
class TimeSyncTests(unittest.TestCase):
    def test_legacy_response_conversion_and_bounds(self):
        import struct
        data=bytearray(22);struct.pack_into('<II',data,12,0xffffffff,0xffffffff)
        self.assertEqual(parse_legacy_clock_response(bytes(data)),0xffffffff*1000000+0xffffffff)
        self.assertEqual(legacy_clock_request(),struct.pack('<II',0,1)+bytes(14))
        for invalid in (b'',bytes(21),bytes(23),bytearray(22)):
            with self.assertRaises(ValueError):parse_legacy_clock_response(invalid)
    def test_ctrl1_exchange_records_monotonic_bounds_and_updates_estimator(self):
        class Transport:
            def read_tracker_clock_ctrl1(self,deadline):
                self.deadline=deadline
                return 9000
        transport=Transport();sync=TimeSyncEstimator();clock=iter((10000000,10100000))
        self.assertTrue(sample_ctrl1_clock(transport,sync,12,clock_ns=lambda:next(clock)))
        self.assertEqual((transport.deadline,sync.offset),(12,1050))

    def test_reject_slow_samples_and_prefer_low_delay_recent_history(self):
        sync=TimeSyncEstimator()
        self.assertTrue(sync.update(10000,10100,9000));self.assertEqual(sync.offset,1050)
        self.assertTrue(sync.update(10200,11200,9000));self.assertEqual(sync.offset,1050)
        self.assertEqual(sync.selected_sample.host_after,10100)
        self.assertFalse(sync.update(12000,18001,10000));self.assertEqual(sync.offset,1050)
        self.assertEqual(sync.selected_sample.host_after,10100)
        self.assertTrue(sync.update(31012000,31012100,31000000));self.assertEqual(sync.offset,12050)
    def test_monotonic_bounded_validation_and_ring(self):
        sync=TimeSyncEstimator()
        for i in range(12):self.assertTrue(sync.update(i*100,i*100+10,i*100))
        self.assertEqual(len(sync.samples),10)
        with self.assertRaises(ValueError):sync.update(0,1,0)
        with self.assertRaises(ValueError):sync.update(2000,1999,0)
        sync.reset();self.assertIsNone(sync.offset);self.assertIsNone(sync.selected_sample)
