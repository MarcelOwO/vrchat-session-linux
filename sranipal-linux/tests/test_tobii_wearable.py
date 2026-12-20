import struct
import unittest
from sranipal_linux.tobii_wearable import decode_wearable_payload, decode_wearable_packet, DecodeError

class WearableDecoderTests(unittest.TestCase):
    PACKET=bytes.fromhex('05 00000004 00010bb8 05 00000004 00020bb9 02 00000004 00000006 03 00000004 ffffffff')

    def test_signed_fixed_point(self):
        fields=decode_wearable_payload(self.PACKET)
        self.assertEqual(len(fields),1)
        self.assertEqual(fields[0].field_id,6)
        self.assertEqual(fields[0].value,-2**-16)

    def test_every_truncation_and_trailing_bytes_rejected(self):
        for index in range(len(self.PACKET)):
            with self.subTest(index=index),self.assertRaises(DecodeError):
                decode_wearable_payload(self.PACKET[:index])
        with self.assertRaises(DecodeError):decode_wearable_payload(self.PACKET+b'\0')

    def test_reject_invalid_tags_lengths_and_bounds(self):
        badtag=bytes([2])+self.PACKET[1:]
        badsize=self.PACKET[:1]+struct.pack('>I',0xffffffff)+self.PACKET[5:]
        too_many=bytes.fromhex('05 00000004 01010bb8')
        for packet in (badtag,badsize,too_many,bytes(65537)):
            with self.assertRaises(DecodeError):decode_wearable_payload(packet)

    def test_unknown_nested_field_is_skipped_before_known_field(self):
        def typed(tag,payload):return bytes([tag])+struct.pack('>I',len(payload))+payload
        def desc(value):return typed(5,struct.pack('>I',value))
        field=desc(0x20bb9)+typed(2,struct.pack('>I',34))
        nested=desc(2<<16)+typed(7,b'abc')+desc(1<<16)+typed(2,b'1234')
        packet=desc((2<<16)|0xbb8)+field+nested+self.PACKET[9:]
        self.assertEqual(decode_wearable_payload(packet),decode_wearable_payload(self.PACKET))
        # Every truncated value is rejected before the known field is read.
        for length in range(len(nested)):
            with self.subTest(length=length),self.assertRaises(DecodeError):
                decode_wearable_payload(desc((1<<16)|0xbb8)+field+nested[:length])

    def test_unknown_descriptor_length_and_nesting_are_bounded(self):
        def typed(tag,payload):return bytes([tag])+struct.pack('>I',len(payload))+payload
        def desc(value):return typed(5,struct.pack('>I',value))
        prefix=desc((1<<16)|0xbb8)+desc(0x20bb9)+typed(2,struct.pack('>I',34))
        for value in (b'\x05\x00\x00\x00\x00'+bytes(4),desc(1<<16)*65+typed(2,b'')):
            with self.assertRaises(DecodeError):decode_wearable_payload(prefix+value)

    def test_fragmented_event_reaches_typed_decoder(self):
        from sranipal_linux.eye_capture import PacketFramer
        from dataclasses import replace
        size=34+len(self.PACKET)
        raw=struct.pack('<II',0,size)+struct.pack('>6I',0x53,0,0,0x505,0,len(self.PACKET)+2)+b'\0\0'+self.PACKET
        framer=PacketFramer(length_mode='total')
        packets=[]
        for byte in raw:
            packets.extend(framer.feed(bytes([byte])))
        framer.finish()
        self.assertEqual(len(packets),1)
        self.assertEqual(decode_wearable_packet(packets[0]),decode_wearable_payload(self.PACKET))
        self.assertEqual(decode_wearable_packet(replace(packets[0],message_id=0xffffffff)),
                         decode_wearable_payload(self.PACKET))
        for bad in (replace(packets[0],message_type=0x52),replace(packets[0],opcode=0x509)):
            with self.assertRaises(DecodeError):decode_wearable_packet(bad)
