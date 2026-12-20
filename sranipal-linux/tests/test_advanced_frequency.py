import os
import struct
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.advanced_frequency import load_frequency, save_frequency
from sranipal_linux.device_properties import decode_device_property
from sranipal_linux.eye_device_control import EyeDeviceControlServer
from sranipal_linux.eye_session import EyeSession, EyeSessionError, SessionState
from sranipal_linux.tobii_protocol import ServiceMessage, ServiceProtocolError
from test_eye_device_control import QueryLink
from test_eye_session import blob, uint, unit


def pairs(*items):
    header = struct.pack('>BIIBII', 5, 4, ((len(items) + 1) << 16) | 256, 2, 4, 99)
    return header + b''.join(struct.pack('>BIIBIIBII', 5, 4, 0x22af8, 2, 4, mode, 2, 4, hz)
                             for mode, hz in items)


class AdvancedFrequencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, XDG_STATE_HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.link = QueryLink()
        self.session = EyeSession(self.link, response_profile='revision', persist_advanced_frequency=True)
        self.addCleanup(self.session.close)

    def reply(self, data=b'', status=0):
        self.link.batch = SimpleNamespace(responses=((None, self.link.reply(data, status)),), expired_requests=(), events=())
        self.session.poll(1)

    def expire(self):
        self.link.batch = SimpleNamespace(responses=(), expired_requests=(self.link.commands[-1],), events=())
        self.session.poll(1)

    def connect(self):
        self.session.start()
        for body in (uint(65544), unit(), uint(1001) + uint(0) + blob(b'challenge'), b''):
            self.reply(body)

    def start_control(self):
        self.connect()
        for _ in self.session.streams:
            self.reply()
        self.reply()
        self.assertEqual(self.session.state, SessionState.STREAMING)
        server = EyeDeviceControlServer(self.session)
        self.addCleanup(server.close)
        return server

    def test_first_start_and_ownership_across_multi_request_set_and_readback(self):
        save_frequency('other-serial', 60)
        server = self.start_control()
        self.assertEqual(self.session.startup_frequency_outcome, 'no_saved_rate')
        token = server.submit('set', 'advanced_output_frequency', 120)['request_id']
        server.advance()
        self.assertEqual(self.link.commands[-1].opcode, 1670)
        self.reply(pairs((2, 90), (8, 120), (3, 120)))
        server.advance()
        self.assertEqual(server.result(token)['outcome'], 'pending')
        self.assertIsNone(load_frequency('serial'))
        self.assertEqual(self.link.commands[-1].opcode, 1660)
        pair = pairs((8, 120))[18:]
        self.assertEqual(self.link.commands[-1].payload, pair)
        self.reply()
        server.advance()
        self.assertEqual(server.result(token)['outcome'], 'acknowledged')
        self.assertTrue(server.result(token)['saved'])
        self.assertEqual(load_frequency('serial'), 120)
        self.assertEqual(load_frequency('other-serial'), 60)
        token = server.submit('query', 'advanced_output_frequency')['request_id']
        server.advance()
        self.assertEqual(self.link.commands[-1].opcode, 1650)
        self.reply(pair)
        server.advance()
        self.assertEqual(server.result(token)['value'], (8, 120))

    def test_startup_reselects_mode_from_second_list(self):
        save_frequency('serial', 90)
        self.connect()
        self.assertEqual(self.link.commands[-1].opcode, 1670)
        self.reply(pairs((2, 90), (7, 120)))
        self.assertEqual(self.link.commands[-1].opcode, 1670)
        self.reply(pairs((4, 90), (5, 90)))
        self.assertEqual(self.link.commands[-1].payload, pairs((4, 90))[18:])
        self.reply()
        self.assertEqual(self.link.commands[-1].opcode, 1220)
        self.assertEqual(self.session.startup_frequency_outcome, 'applied')

    def test_single_advertised_mode_skips_startup_setting(self):
        save_frequency('serial', 90)
        self.connect()
        self.reply(pairs((2, 90)))
        self.assertEqual(self.link.commands[-1].opcode, 1220)
        self.assertEqual(self.session.startup_frequency_outcome, 'unavailable')

    def test_missing_or_zero_mode_and_device_rejections_preserve_old_setting(self):
        self.start_control()
        save_frequency('serial', 60)
        for data in (pairs((0, 90), (5, 90)), pairs((4, 120)), b'invalid'):
            self.session.set_advanced_output_frequency(90)
            self.reply(data)
            self.assertEqual(self.link.commands[-1].opcode, 1670)
            self.assertEqual(self.session.device_property_updates['advanced_output_frequency']['outcome'], 'rejected')
        self.session.set_advanced_output_frequency(90)
        self.reply(pairs((2, 90)))
        self.reply(status=2)
        self.assertEqual(load_frequency('serial'), 60)
        self.assertFalse(self.session.frequency_write_unconfirmed)

    def test_expiry_before_and_after_write(self):
        server = self.start_control()
        for write, expected in ((False, 'failed'), (True, 'uncertain')):
            token = server.submit('set', 'advanced_output_frequency', 90)['request_id']
            server.advance()
            if write:
                self.reply(pairs((1, 90)))
            self.expire()
            server.advance()
            self.assertEqual(server.result(token)['outcome'], expected)
            self.assertEqual(self.session.frequency_write_unconfirmed, write)
            self.assertIsNone(load_frequency('serial'))
        with self.assertRaises(EyeSessionError):
            self.session.set_advanced_output_frequency(90)
        self.session.fail()
        self.assertTrue(self.session.frequency_write_unconfirmed)

    def test_startup_missing_second_rate_continues_without_write(self):
        save_frequency('serial', 60)
        self.connect()
        self.reply(pairs((1, 60), (2, 120)))
        self.reply(pairs((2, 120)))
        self.assertEqual(self.session.startup_frequency_outcome, 'rate_unavailable')
        self.assertEqual(self.link.commands[-1].opcode, 1220)
        self.assertFalse(self.session.frequency_write_unconfirmed)

    def test_lists_validate_lengths_and_support_full_descriptor_count(self):
        for data in (b'', pairs((2, 90))[:-1], pairs() + b'x', pairs()[:5] + bytes(4) + pairs()[9:]):
            with self.assertRaises(ServiceProtocolError):
                decode_device_property(ServiceMessage(0x52, 1, 0, 1670, 0, data))
        items = ((0xffffffff, 0xffffffff),) * 4094
        self.assertEqual(decode_device_property(ServiceMessage(0x52, 1, 0, 1670, 0, pairs(*items))), items)
