import contextlib
import io
import struct
from unittest.mock import patch
import unittest

from sranipal_linux.device_properties import decode_device_property
from sranipal_linux.eye_device_control import EyeDeviceControlServer, main
from sranipal_linux.eye_session import EyeSession, EyeSessionError, SessionState
from sranipal_linux.tobii_protocol import ServiceMessage, ServiceProtocolError
from test_eye_session import Link, uint


def desc(value):
    return struct.pack('>BII', 5, 4, value)


def catalog(*rows):
    data = desc((len(rows)+1)<<16 | 0x100) + uint(21)
    for wire_id, first, second, value in rows:
        data += desc(0x41389) + uint(wire_id)
        for string in (first, second):
            data += struct.pack('>BII', 20, 4+len(string), len(string)) + string
        data += uint(value)
    return data


def reply(payload):
    return ServiceMessage(0x52, 1, 0, 1200, 0, payload)


class StreamCatalogTests(unittest.TestCase):
    def test_public_query_keeps_device_order_unknown_ids_duplicates_and_c_strings(self):
        link = Link()
        session = EyeSession(link, response_profile='platform-service')
        session.state = SessionState.STREAMING
        control = EyeDeviceControlServer(session)
        self.addCleanup(session.close)
        self.addCleanup(control.close)
        token = control.submit('query', 'stream_types')['request_id']
        control.advance()
        self.assertEqual((link.commands[-1].opcode, link.commands[-1].payload), (1200, b''))
        session._accept_response(link.reply(catalog((0x509, b'abc\0tail', b'x'*64, 10),
                                                    (0xffffffff, b'?', b'', 0),
                                                    (0x509, b'\xff', b'', 7))))
        control.advance()
        result = control.result(token)
        self.assertEqual(result['outcome'], 'complete')
        self.assertEqual(result['value'], (dict(wire_id=0x509, platform_type=14, value=10, text_1='abc', text_2='x'*63),
                                           dict(wire_id=0xffffffff, platform_type=0, value=0, text_1='?', text_2=''),
                                           dict(wire_id=0x509, platform_type=14, value=7, text_1='ÿ', text_2='')))

    def test_column_queries_keep_the_stream_and_result_attached_to_the_request(self):
        link = Link()
        session = EyeSession(link, response_profile='platform-service')
        session.state = SessionState.STREAMING
        self.addCleanup(session.close)
        control = EyeDeviceControlServer(session)
        self.addCleanup(control.close)
        for invalid in (None, True, 1, 0x503, 0xffffffff, '1285'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                control.submit('query', 'stream_columns', invalid)
        self.assertEqual(link.commands, [])
        results = []
        for stream, column in ((0x505, 1), (0x508, 15)):
            token = control.submit('query', 'stream_columns', stream)['request_id']
            control.advance()
            self.assertEqual((link.commands[-1].opcode, link.commands[-1].payload), (1210, uint(stream)))
            data = desc(0x20100)+uint(0)+desc(0x51388)+uint(column)
            data += struct.pack('>BII', 20, 5, 1)+b'a'+struct.pack('>BII', 20, 5, 1)+b'b'
            session._accept_response(link.reply(data+uint(0xffffffff)+uint(7)))
            control.advance()
            results.append((token, stream, column))
        for token, stream, column in results:
            result = control.result(token)
            self.assertEqual(result['outcome'], 'complete')
            self.assertEqual(result['stream_id'], stream)
            self.assertEqual(result['value'], (dict(column_id=column,value_1=0xffffffff,value_2=7,
                                                     text_1='a',text_2='b'),))
        token = control.submit('query', 'stream_columns', 0x508)['request_id']
        control.advance()
        session._accept_response(link.reply(catalog((0x505, b'', b'', 1))))
        control.advance()
        self.assertEqual(control.result(token)['outcome'], 'failed')

    def test_client_parses_decimal_and_hex_stream_ids_and_validates_before_submission(self):
        with patch('sranipal_linux.eye_device_control.request_control', return_value={'outcome':'queued'}) as send:
            with contextlib.redirect_stdout(io.StringIO()):
                for value in ('0x505', '1285'):
                    self.assertEqual(main(['query', 'stream_columns', value]), 0)
                    send.assert_called_with({'action':'query','property':'stream_columns','value':0x505},directory=None)
            with contextlib.redirect_stderr(io.StringIO()):
                for args in (['query','stream_columns'], ['query','stream_columns','0x503'], ['query','stream_types','0x505']):
                    with self.assertRaises(SystemExit):
                        main(args)
            self.assertEqual(send.call_count, 2)

    def test_hosted_startup_enumerates_before_subscriptions_and_retires_on_rejection(self):
        for malformed, status in ((False, 0), (False, 7), (True, 0)):
            link = Link()
            session = EyeSession(link, response_profile='platform-service', discover_stream_types=True)
            self.addCleanup(session.close)
            session.state = SessionState.STARTUP_TRACKER_STATE
            session.pending = (5, 1490)
            session.accept(ServiceMessage(0x52, 5, 0, 1490, 0, b''))
            self.assertEqual(session.state, SessionState.DISCOVERING_STREAMS)
            self.assertEqual(link.commands[-1].opcode, 1200)
            response = link.reply(b'bad' if malformed else catalog(), status=status)
            if status or malformed:
                with self.assertRaisesRegex(EyeSessionError, '1200'):
                    session.accept(response)
                self.assertTrue(link.closed)
                self.assertEqual(len(link.commands), 1)
            else:
                session.accept(response)
                self.assertEqual(session.device_properties['stream_types'], ())
                self.assertEqual(link.commands[-1].opcode, 1220)

    def test_size_bounds_invalid_envelopes_and_truncated_lists(self):
        data = catalog((0x505, b'', b'', 1))
        for body in (desc(0x100)+uint(0), desc((77<<16)|0x100)+uint(0),
                     data[:18]+desc(0x41388)+data[27:], data[:-1], data+b'X',
                     data[:36]+struct.pack('>BII',20,10,2)+data[45:]):
            with self.subTest(body=body), self.assertRaises(ServiceProtocolError):
                decode_device_property(reply(body))
        self.assertEqual(decode_device_property(reply(catalog())), ())
