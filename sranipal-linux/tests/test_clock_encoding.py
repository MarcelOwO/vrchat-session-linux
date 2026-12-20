import unittest
from sranipal_linux.clock_encoding import encode_clock_words,decode_clock_words,linux_sdk_clock

class ClockEncodingTests(unittest.TestCase):
    def test_wrap_and_signed_input(self):
        for value in (0,1,(1<<20)-1,1<<20,(1<<40)-1,1<<40,-1,-(1<<63),(1<<63)-1):
            self.assertEqual(decode_clock_words(*encode_clock_words(value)),value&((1<<40)-1))
    def test_invalid_values_rejected(self):
        for value in (True,1.5,1<<63,-(1<<63)-1):
            with self.assertRaises(ValueError):encode_clock_words(value)
        for low,high in ((-1,0),(0,1<<20),(True,0),(1.0,0)):
            with self.assertRaises(ValueError):decode_clock_words(low,high)
    def test_linux_clock_uses_microseconds_and_wraps_to_source_width(self):
        self.assertEqual(linux_sdk_clock(clock_ns=lambda:((1<<40)+27)*1000+999),27)
        with self.assertRaises(ValueError):linux_sdk_clock(clock_ns=lambda:-1)
