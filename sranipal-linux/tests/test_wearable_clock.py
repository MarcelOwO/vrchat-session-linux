import unittest
from sranipal_linux.wearable_clock import wearable_clock_metadata
from sranipal_linux.tobii_wearable import WearableField,DecodeError
class WearableClockTests(unittest.TestCase):
    def test_offset_wrap_and_callback_fields(self):
        fields=(WearableField(1,2**64-5),WearableField(15,123),WearableField(14,456))
        data=wearable_clock_metadata(fields,offset=1005)
        self.assertEqual((data.source_timestamp,data.adjusted_timestamp,data.source_frame,data.secondary,data.htc_timestamp_div1000),(2**64-5,1000,123,456,1))
    def test_missing_and_bad_offsets_rejected_and_duplicate_header_uses_final_values(self):
        fields=(WearableField(1,1),WearableField(15,2),WearableField(14,3))
        with self.assertRaises(DecodeError):wearable_clock_metadata(fields[:-1],offset=0)
        repeated=fields+(WearableField(1,1000),WearableField(15,9),WearableField(14,8))
        data=wearable_clock_metadata(repeated,offset=0)
        self.assertEqual((data.source_timestamp,data.source_frame,data.secondary),(1000,9,8))
        with self.assertRaises(ValueError):wearable_clock_metadata(fields,offset=True)

    def test_partial_metadata_still_requires_timestamp_and_frame(self):
        fields = (WearableField(1,10000),WearableField(15,7))
        clock = wearable_clock_metadata(fields,offset=250,allow_partial=True)
        self.assertIsNone(clock.secondary)
        self.assertEqual((clock.source_frame,clock.adjusted_timestamp),(7,10250))
        for invalid in (fields[:1],fields[1:],fields+(WearableField(14,None),)):
            with self.assertRaises(DecodeError):
                wearable_clock_metadata(invalid,offset=0,allow_partial=True)
