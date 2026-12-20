import struct
import unittest
from sranipal_linux.runtime_protocol import RuntimeRequestHeader,RuntimeRequestIds,context_registration

class RuntimeProtocolTests(unittest.TestCase):
    def test_header_fields_and_registration_payload(self):
        packet=context_registration(0x12345678,0xffff,'0.1.0-linux')
        self.assertEqual(packet[:14],bytes.fromhex('78563412ffff0100000000000000'))
        self.assertEqual(packet[14:],b'0.1.0-linux')
        self.assertEqual(RuntimeRequestHeader.decode(packet[:14]),RuntimeRequestHeader(0x12345678,65535,1))
        value=RuntimeRequestHeader(1,2,3,4,5,6)
        self.assertEqual(value.encode(),struct.pack('<I5H',1,2,3,4,5,6))

    def test_sequence_uses_sixteen_bit_rollover_including_zero(self):
        ids=RuntimeRequestIds(65534)
        self.assertEqual([ids.next() for _ in range(3)],[65535,0,1])
        ids=RuntimeRequestIds(32766)
        self.assertEqual([ids.next() for _ in range(3)],[32767,32768,32769])

    def test_invalid_headers_and_versions_never_produce_packets(self):
        for value in (True,-1,1<<32):
            with self.assertRaises(ValueError):RuntimeRequestHeader(value,1,1).encode()
        for index in range(1,6):
            values=[1]*6;values[index]=65536
            with self.assertRaises(ValueError):RuntimeRequestHeader(*values).encode()
        for version in ('','a\0b','ä','a'*129,None):
            with self.assertRaises(ValueError):context_registration(1,1,version)
        for data in (b'',bytes(13),bytes(15),bytearray(14)):
            with self.assertRaises(ValueError):RuntimeRequestHeader.decode(data)
