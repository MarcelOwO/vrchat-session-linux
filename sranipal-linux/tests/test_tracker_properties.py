import struct
import unittest

from sranipal_linux.tracker_properties import decode_tracker_properties, tracker_properties_query, tracker_properties_supported
from sranipal_linux.tobii_protocol import ServiceMessage, ServiceProtocolError


def field(identity, value):
    return struct.pack('>BIIBIIBII', 5, 4, 0x22710, 2, 4, identity, 20, len(value)+4, len(value)) + value


def response(body, status=0, opcode=1330):
    return ServiceMessage(0x52, 1, 0, opcode, status, body)


class TrackerPropertiesTests(unittest.TestCase):
    def test_device_control_reads_optional_metadata_and_enforces_the_negotiated_floor(self):
        from sranipal_linux.eye_device_control import EyeDeviceControlServer
        from sranipal_linux.eye_session import EyeSession, SessionState
        from sranipal_linux.control_protocol import UnsupportedControlProtocol
        from test_eye_session import Link
        link = Link()
        session = EyeSession(link, response_profile='platform-service')
        self.addCleanup(session.close)
        session.state = SessionState.STREAMING
        session.protocol_version = 0x10003
        with self.assertRaises(UnsupportedControlProtocol):
            session.query_device_property('tracker_properties')
        self.assertEqual(link.commands, [])
        session.protocol_version = 0x10004
        control = EyeDeviceControlServer(session)
        self.addCleanup(control.close)
        token = control.submit('query', 'tracker_properties')['request_id']
        control.advance()
        self.assertEqual(link.commands[-1].opcode, 1330)
        session._accept_response(link.reply(field(0, b'VR') + field(8, b'lot')))
        control.advance()
        self.assertEqual(control.result(token)['value'], {'integration_type':'VR','lot_id':'lot'})

    def test_version_gate_and_empty_read(self):
        self.assertFalse(tracker_properties_supported(0x10003))
        self.assertTrue(tracker_properties_supported(0x10004))
        self.assertEqual(tracker_properties_query(1).payload, b'')
        self.assertEqual(tracker_properties_query(1).opcode, 1330)
        self.assertEqual(decode_tracker_properties(response(b'')), {})

    def test_presence_wire_truncation_and_last_value(self):
        data = field(2, b'ignored') + field(5, b'false') + field(0, b'') + field(8, b'L'*90)
        data += field(5, b'true\0unused') + field(4, b'x'*121) + field(11, b'\xff')
        self.assertEqual(decode_tracker_properties(response(data)), {
            'integration_type': '', 'field_5': True, 'lot_id': 'L'*64,
            'sub_platform_type': 'x'*119, 'calibration_date': 'ÿ'})

    def test_rejects_malformed_or_failed_responses(self):
        packet = field(0, b'VR')
        cases = [response(packet, status=7), response(packet, opcode=1490), response(field(1, b'yes')),
                 response(packet[:-1]), response(packet + b'!'), response(packet[:8] + b'\x01' + packet[9:]),
                 response(packet[:19] + struct.pack('>I', 5) + packet[23:])]
        for candidate in cases:
            with self.subTest(candidate=candidate), self.assertRaises(ServiceProtocolError):
                decode_tracker_properties(candidate)
