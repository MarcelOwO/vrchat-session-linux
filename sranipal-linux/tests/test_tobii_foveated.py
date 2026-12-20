import struct
import unittest
from dataclasses import replace
from sranipal_linux.eye_capture import PacketFramer
from sranipal_linux.tobii_foveated import decode_foveated_payload,decode_foveated_packet,foveated_native_record
from sranipal_linux.tobii_wearable import DecodeError,WearableField

def typed(tag,body):return bytes([tag])+struct.pack('>I',len(body))+body
def desc(value):return typed(5,struct.pack('>I',value))
def field(identity,value):return desc(0x20bb9)+typed(2,struct.pack('>I',identity))+value

class FoveatedDecoderTests(unittest.TestCase):
    def test_native_record_layout_and_enum_update_behavior(self):
        fields=(WearableField(1,0x123456789abcdef0),WearableField(2,2),WearableField(2,3),
                WearableField(3,(1.,2.,3.)),WearableField(5,(-1.,0.,.5)),WearableField(6,.25))
        record=foveated_native_record(fields)
        self.assertEqual(len(record),56)
        self.assertEqual(struct.unpack_from('<QI',record),(0x123456789abcdef0,2))
        self.assertEqual(struct.unpack_from('<3f',record,12),(1.,2.,3.))
        self.assertEqual(struct.unpack_from('<3f',record,24),(0.,0.,0.))
        self.assertEqual(struct.unpack_from('<3f',record,36),(-1.,0.,.5))
        self.assertEqual(struct.unpack_from('<f',record,48)[0],.25)
        self.assertEqual(record[52:],bytes(4))
        self.assertEqual(foveated_native_record(()),bytes(56))
        with self.assertRaises(DecodeError):foveated_native_record((WearableField(3,(1.,2.)),))
    def test_known_fields_unknown_nested_and_truncation(self):
        vector=desc(0x31f42)+b''.join(typed(3,struct.pack('>i',v)) for v in (-65536,0,32768))
        payload=(desc((4<<16)|0xbb8)+field(1,typed(6,struct.pack('>Q',100)))+
                 field(8,desc(1<<16)+typed(7,b'abc'))+field(3,vector)+field(6,typed(3,struct.pack('>i',-1))))
        parsed=decode_foveated_payload(payload)
        self.assertEqual([(p.field_id,p.value) for p in parsed],[(1,100),(3,(-1.,0.,.5)),(6,-2**-16)])
        for i in range(len(payload)):
            with self.subTest(i=i),self.assertRaises(DecodeError):decode_foveated_payload(payload[:i])
        with self.assertRaises(DecodeError):decode_foveated_payload(payload+b'\0')

    def test_framed_event_is_explicitly_selected(self):
        payload=desc((1<<16)|0xbb8)+field(2,typed(2,struct.pack('>I',42)))
        raw=struct.pack('<II',0,34+len(payload))+struct.pack('>6I',0x53,0,0,0x509,0,len(payload)+2)+b'\0\0'+payload
        framer=PacketFramer(length_mode='total');packets=[]
        for byte in raw:packets.extend(framer.feed(bytes([byte])))
        framer.finish();self.assertEqual(len(packets),1)
        self.assertEqual(decode_foveated_packet(packets[0])[0].value,42)
        self.assertEqual(decode_foveated_packet(replace(packets[0],message_id=1))[0].value,42)
        for bad in (replace(packets[0],opcode=0x505),replace(packets[0],message_type=0x4e)):
            with self.assertRaises(DecodeError):decode_foveated_packet(bad)
