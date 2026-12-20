import struct
import unittest
from sranipal_linux.tobii_foveated_callback import foveated_callback_record
from sranipal_linux.tobii_wearable import DecodeError

class FoveatedCallbackTests(unittest.TestCase):
    def test_copy_zeroing_and_unknown_enum(self):
        native=bytearray(range(56));initial=bytes([0xcc])*52
        for code in (0,1,2,42):
            struct.pack_into('<I',native,8,code)
            result=foveated_callback_record(bytes(native),initial)
            self.assertEqual(result[:8],native[:8]);self.assertEqual(result[12:36],bytes(24))
            self.assertEqual(result[36:52],native[36:52])
            self.assertEqual(result[8:12],struct.pack('<I',code) if code<3 else initial[8:12])
    def test_rejects_wrong_length(self):
        for data in (None,bytes(55),bytearray(56)):
            with self.assertRaises(DecodeError):foveated_callback_record(data)
        with self.assertRaises(DecodeError):foveated_callback_record(bytes(56),bytes(51))
