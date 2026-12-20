import unittest
from sranipal_linux.eye_hid import build_tracking_status

class TrackingStatusReportTests(unittest.TestCase):
    def test_report_encodes_zero_and_nonzero(self):
        for value,encoded in ((0,0x10),(1,0x11),(255,0x11)):
            report=build_tracking_status(value)
            self.assertEqual(len(report),64)
            expected=bytearray(64);expected[:4]=b'\x04\x78\x29\x38';expected[10]=4;expected[46]=encoded
            self.assertEqual(report,bytes(expected))
    def test_invalid_status_is_rejected(self):
        for value in (-1,256,True,1.,None):
            with self.subTest(value=value),self.assertRaises(ValueError):build_tracking_status(value)
