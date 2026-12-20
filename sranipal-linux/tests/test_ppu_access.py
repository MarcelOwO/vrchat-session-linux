"""Startup gates before metadata and stream authorization; no device I/O."""
import hashlib
import hmac
from types import SimpleNamespace
import unittest

from sranipal_linux.eye_session import EyeSession, EyeSessionError, SessionState
from sranipal_linux.ppu_access import decode_ppu_state, ppu_authorization
from sranipal_linux.tobii_protocol import ServiceMessage
from test_eye_session import Link, uint, blob


class PpuAccessTests(unittest.TestCase):
    def begin(self, first=1, feature=77, access=0):
        link = Link()
        session = EyeSession(link, response_profile='platform-service')
        session.start()
        session.accept(link.reply(uint(65544)))
        self.assertEqual(link.commands[-1].opcode, 1600)
        session.accept(link.reply(uint(first) + uint(feature) + uint(access)))
        return link, session

    def test_inactive_or_already_authorized_proceeds_to_metadata(self):
        for first, access in ((0, 0), (0, 1), (1, 1), (2, 0xffffffff)):
            with self.subTest(first=first, access=access):
                link, session = self.begin(first, access=access)
                self.assertEqual([c.opcode for c in link.commands], [1000, 1600, 1420])
                self.assertFalse(session.ppu_authorized)
                self.assertEqual(session.state, SessionState.UNIT_INFO)

    def test_authorization_uses_reported_feature_and_returned_challenge_fields(self):
        link, session = self.begin(first=2, feature=77)
        challenge_request = link.commands[-1]
        self.assertEqual(challenge_request.opcode, 1900)
        self.assertEqual(challenge_request.payload[:9], uint(77))
        self.assertIsNone(session.unit_info)
        response = uint(88) + uint(3) + blob(b'challenge\0bytes')
        session.accept(link.reply(response))
        self.assertEqual(link.commands[-1].opcode, 1910)
        digest = hmac.new(b'aaaaaaaabbbbbbbbccccccccdddddddd', b'challenge\0bytes', hashlib.md5).digest()
        self.assertEqual(link.commands[-1].payload, uint(88) + uint(3) + blob(digest))
        self.assertFalse(session.ppu_authorized)
        session.accept(link.reply())
        self.assertTrue(session.ppu_authorized)
        self.assertEqual([c.opcode for c in link.commands], [1000, 1600, 1900, 1910, 1420])

    def test_rejection_at_every_stage_ends_startup(self):
        for stage in (1600, 1900, 1910):
            link = Link()
            session = EyeSession(link, response_profile='platform-service')
            session.start(); session.accept(link.reply(uint(65544)))
            if stage != 1600:
                session.accept(link.reply(uint(1) + uint(77) + uint(0)))
            if stage == 1910:
                session.accept(link.reply(uint(77) + uint(0) + blob(b'challenge')))
            with self.subTest(stage=stage), self.assertRaisesRegex(EyeSessionError, f'opcode {stage}'):
                session.accept(link.reply(status=0x20000505))
            self.assertEqual(session.state, SessionState.FAILED)
            self.assertTrue(link.closed)
            self.assertFalse(session.ppu_authorized)
            self.assertNotIn(1420, [c.opcode for c in link.commands])
            self.assertEqual(session.startup_rejection['opcode'], stage)

    def test_malformed_replies_do_not_open_later_stages(self):
        for stage, payload in ((1600, b''), (1600, uint(0)*2), (1600, uint(0)*4),
                               (1900, uint(77)+uint(0)), (1900, uint(77)+uint(0)+blob(b'c')+b'x'),
                               (1910, b'x')):
            link = Link()
            session = EyeSession(link, response_profile='platform-service')
            session.start(); session.accept(link.reply(uint(65544)))
            if stage != 1600:
                session.accept(link.reply(uint(1) + uint(77) + uint(0)))
            if stage == 1910:
                session.accept(link.reply(uint(77) + uint(0) + blob(b'c')))
            with self.subTest(stage=stage, payload=payload), self.assertRaises((ValueError, EyeSessionError)):
                session.accept(link.reply(payload))
            self.assertTrue(link.closed)
            self.assertFalse(session.ppu_authorized)
            self.assertNotIn(1420, [c.opcode for c in link.commands])

    def test_stale_challenge_does_not_replace_pending_request(self):
        link, session = self.begin()
        pending = session.pending
        with self.assertRaises(EyeSessionError):
            session.accept(ServiceMessage(0x52, 999, 0, 1900, 0, uint(1)+uint(0)+blob(b'c')))
        self.assertEqual(session.pending, pending)
        self.assertEqual(len(link.commands), 3)

    def test_timeout_does_not_retry_authorization_or_read_metadata(self):
        link, session = self.begin()
        session.accept(link.reply(uint(77) + uint(0) + blob(b'c')))
        link.poll = lambda _: SimpleNamespace(expired_requests=(link.commands[-1],))
        with self.assertRaisesRegex(EyeSessionError, 'opcode 1910'):
            session.poll(1)
        self.assertTrue(link.closed)
        self.assertFalse(session.ppu_authorized)
        self.assertEqual(len(link.commands), 4)

    def test_empty_challenge_is_supported(self):
        command = ppu_authorization(1, uint(9)+uint(2)+blob(b''))
        self.assertEqual(command.opcode, 1910)
        self.assertEqual(len(command.payload), 43)


if __name__ == '__main__':
    unittest.main()
