import struct
import unittest
from sranipal_linux.limited_image_event import decode_limited_image_fields,ImageRegion,ImageLed
from sranipal_linux.tobii_wearable import DecodeError

def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
def uint(value,tag=2):return typed(tag,struct.pack('>I',value))
def event(blob=b'pixels'):
    fields=((1,typed(6,struct.pack('>Q',2**63+5))),(3,uint(77)),(15,typed(0x15,struct.pack('>I',len(blob))+blob)))
    return uint((len(fields)<<16)|0xbb8,5)+b''.join(uint(0x20bb9,5)+uint(k)+v for k,v in fields)
class LimitedImageTests(unittest.TestCase):
    def test_duplicate_fields_preserve_order_and_last_scalar_wins_in_collection(self):
        from sranipal_linux.image_collection import image_collection_from_fields
        data=uint(0x20bb8,5)+uint(0x20bb9,5)+uint(3)+uint(123)+uint(0x20bb9,5)+uint(3)+uint(456)
        fields=decode_limited_image_fields(data)
        self.assertEqual([(field.field_id,field.value) for field in fields],[(3,123),(3,456)])
        collection=image_collection_from_fields(fields)
        self.assertEqual(struct.unpack_from('<I',collection.record,12)[0],456)
    def test_region_and_led_lists_preserve_values_and_metadata(self):
        def fixed(value):return typed(3,struct.pack('>i',value))
        region=uint(0x20100,5)+uint(11)+uint(0x932c8,5)+uint(5)+fixed(65536)+fixed(-32768)+b''.join(uint(x) for x in range(6))
        led=uint(0x20100,5)+uint(12)+uint(0x42ee0,5)+uint(1)+uint(2)+uint(3)+fixed(32768)
        data=uint(0x20bb8,5)+uint(0x20bb9,5)+uint(8)+region+uint(0x20bb9,5)+uint(14)+led
        fields=decode_limited_image_fields(data)
        self.assertEqual(fields[0].value.metadata,11)
        self.assertEqual(fields[0].value.items,(ImageRegion(5,1.0,-.5,tuple(range(6))),))
        self.assertEqual(fields[1].value.items,(ImageLed((1,2,3),.5),))
    def test_scalar_blob_fields_are_preserved_without_guessing_dimensions(self):
        fields=decode_limited_image_fields(event())
        self.assertEqual([(x.field_id,x.value) for x in fields],[(1,2**63+5),(3,77),(15,b'pixels')])
    def test_nested_unknown_fields_are_skipped_before_known_fields(self):
        unknown=uint(0x20bb9,5)+uint(16)+uint(0x20001,5)+typed(7,b'abc')+uint(0x10002,5)+typed(4,b'12345678')
        known=uint(0x20bb9,5)+uint(3)+uint(77)
        data=uint(0x20bb8,5)+unknown+known
        self.assertEqual([(f.field_id,f.value) for f in decode_limited_image_fields(data)],[(3,77)])
        with self.assertRaises(DecodeError):decode_limited_image_fields(data[:-1])
        malformed=uint(0x10bb8,5)+uint(0x20bb9,5)+uint(16)+typed(5,b'bad')
        with self.assertRaises(DecodeError):decode_limited_image_fields(malformed)
    def test_truncated_and_trailing_fields_are_rejected(self):
        for data in (event()[:-1],event()+b'\0',uint(0x10bb8,5)+uint(0x20bb9,5)+uint(8)):
            with self.assertRaises(DecodeError):decode_limited_image_fields(data)
