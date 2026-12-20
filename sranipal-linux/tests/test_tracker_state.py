import struct
import unittest
from sranipal_linux.tobii_protocol import ServiceMessage,ServiceProtocolError
from sranipal_linux.tracker_state import decode_tracker_state,tracker_boolean_record,tracker_runtime_record,parse_tracker_uint32,observations_from_tracker_record

def field(index,value):
    raw=value.encode('ascii')
    return struct.pack('>BIIBIIBII',5,4,0x22710,2,4,index,0x14,len(raw)+4,len(raw))+raw

def message(payload=b'',*,opcode=1490,status=0,kind=0x52):
    return ServiceMessage(kind,1,0,opcode,status,payload)

class TrackerStateTests(unittest.TestCase):
    def test_named_state_observations_preserve_unknowns(self):
        state=decode_tracker_state(message(field(1,'false')+field(3,'true')))
        observed=observations_from_tracker_record(tracker_runtime_record(state))
        self.assertFalse(observed.power_save_active);self.assertTrue(observed.device_paused)
        self.assertIsNone(observed.calibration_active)
    def test_original_unsigned_numeric_state_and_presence(self):
        for text,value in (('077',63),('0xFF',255),('-1',0xffffffff),('4294967296',0xffffffff),
                           ('-4294967295',1),('-4294967296',0xffffffff),('12tail',12),('09',0),('',0)):
            with self.subTest(text=text):self.assertEqual(parse_tracker_uint32(text),value)
        state=decode_tracker_state(message(field(7,'077')+field(7,'-1')))
        initial=bytes([0x55])*48;record=tracker_runtime_record(state,initial)
        self.assertEqual(record[:40],initial[:40])
        self.assertEqual(struct.unpack_from('<II',record,40),(0xffffffff,1))
        self.assertEqual(tracker_runtime_record(decode_tracker_state(message()),initial),initial)
    def test_repeated_state_fields_update_values_and_preserve_missing_slots(self):
        state=decode_tracker_state(message(field(8,'true')+field(1,'true')+field(8,'false')))
        self.assertFalse(state.calibration_active)
        self.assertEqual(state.fields,((8,'true'),(1,'true'),(8,'false')))
        initial=b'\x55'*40;record=tracker_boolean_record(state,initial)
        self.assertEqual(struct.unpack_from('<II',record,0),(1,1))
        self.assertEqual(struct.unpack_from('<II',record,32),(0,1))
        self.assertEqual(record[8:32],initial[8:32])
        with self.assertRaises(ServiceProtocolError):tracker_boolean_record(decode_tracker_state(message(field(1,'unknown'))))
    def test_fields_and_missing_calibration(self):
        self.assertIsNone(decode_tracker_state(message()).calibration_active)
        self.assertTrue(decode_tracker_state(message(field(1,'ignored')+field(8,'true'))).calibration_active)
        self.assertFalse(decode_tracker_state(message(field(8,'false'))).calibration_active)
    def test_c_strings_are_consumed_and_projected_like_the_usb_property_record(self):
        body = field(0,'true\0padding') + field(999,'x'*200) + field(8,'false')
        state = decode_tracker_state(message(body))
        self.assertEqual(state.fields, ((0,'true'),(999,'x'*119),(8,'false')))
        self.assertEqual(len(decode_tracker_state(message(field(42,'')*82)).fields),82)
        with self.assertRaises(ServiceProtocolError):
            decode_tracker_state(message(field(42,'')*83))

    def test_rejects_wrong_or_malformed_reply(self):
        for value in (message(opcode=1491),message(status=1),message(kind=0x53),
                      message(field(8,'yes')),
                      message(field(8,'true')[:-1]),message(field(8,'a\0b'))):
            with self.subTest(value=value),self.assertRaises(ServiceProtocolError):decode_tracker_state(value)
