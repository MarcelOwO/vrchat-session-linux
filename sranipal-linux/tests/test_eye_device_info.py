import struct
import unittest
from sranipal_linux.eye_device_info import parse_device_info
from sranipal_linux.eye_capture import ProtocolError

def response(payload):return bytes(20)+struct.pack('<I',len(payload))+payload
GOOD=b'/hw/platformtype=VR4U2P2\n/fw/t2serverversion=3.4.0-ee6bcb43\n/fw/fwversion=2.41.0-942e3e4\n'
class DeviceInfoTests(unittest.TestCase):
    def test_profile_accepts_valid_response(self):
        self.assertEqual(parse_device_info(response(GOOD))['/hw/platformtype'],'VR4U2P2')
    def test_rejects_truncated_duplicate_and_wrong_firmware(self):
        for data in (response(GOOD)[:-1],response(GOOD+b'/hw/platformtype=VR4U2P2\n'),response(GOOD.replace(b'2.41.0',b'9.99.9')),response(GOOD+b'badline\n')):
            with self.assertRaises(ProtocolError):parse_device_info(data)

    def test_platform_service_selects_known_properties_and_keeps_value_after_first_equals(self):
        payload = b'header\n/vendor/extra=1=2\n/vendor/extra=\xe9\n' + GOOD + b'/fw/upgradeprotocolversion=type=1\n'
        fields = parse_device_info(response(payload), response_profile='platform-service')
        self.assertEqual(fields, {**parse_device_info(response(GOOD)), '/fw/upgradeprotocolversion':'type=1'})

    def test_platform_service_rejects_incomplete_and_conflicting_identity(self):
        for data in (response(GOOD)[:-1], response(GOOD+b'/hw/platformtype=other\n'),
                     response(GOOD.replace(b'VR4U2P2', b'OTHER')),
                     response(GOOD.replace(b'2.41.0',b'9.99.9'))):
            with self.assertRaises(ProtocolError):
                parse_device_info(data, response_profile='platform-service')

    def test_platform_service_reports_server_version_independently_of_firmware_gate(self):
        t2 = b'/fw/t2serverversion=3.4.0-ee6bcb43\n'
        for value in (b'3.5.0-other-build', None):
            payload = GOOD.replace(t2, b'' if value is None else b'/fw/t2serverversion=' + value + b'\n')
            with self.subTest(value=value):
                fields = parse_device_info(response(payload), response_profile='platform-service')
                self.assertEqual(fields.get('/fw/t2serverversion'), value.decode() if value else None)
                with self.assertRaises(ProtocolError):
                    parse_device_info(response(payload), response_profile='revision')
