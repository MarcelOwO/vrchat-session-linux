"""Image access must cover one subscription, including its failure cleanup."""
from types import SimpleNamespace
import unittest

from sranipal_linux.eye_session import EyeSession, EyeSessionError, SessionState
from test_eye_session import Link, uint, blob, unit, tracker_property
from test_stream_catalog import catalog


class StreamAccessScopeTests(unittest.TestCase):
    def start(self, streams, **options):
        link = Link()
        session = EyeSession(link, response_profile='platform-service', streams=streams,
                             discover_stream_types=True, **options)
        session.start()
        for payload in (uint(65544), uint(0)*3, unit(), tracker_property(), b'', catalog()):
            session.accept(link.reply(payload))
        self.addCleanup(session.close)
        return link, session

    def authorize(self, link, session):
        self.assertEqual(link.commands[-1].opcode, 1900)
        session.accept(link.reply(uint(1001)+uint(2)+blob(b'challenge')))
        self.assertEqual(link.commands[-1].opcode, 1911)
        session.accept(link.reply())

    def test_camera_access_is_adjacent_to_its_subscription(self):
        for streams in ((0x505,0x50b,0x509), (0x50b,0x505), (0x508,0x50b)):
            with self.subTest(streams=streams):
                link, session = self.start(streams)
                for stream in streams:
                    if stream == 0x50b:
                        self.authorize(link, session)
                    self.assertEqual(link.commands[-1].opcode, 1220)
                    self.assertEqual(link.commands[-1].payload[:9], uint(stream))
                    session.accept(link.reply())
                    if stream == 0x50b:
                        self.assertEqual(link.commands[-1].opcode, 1915)
                        session.accept(link.reply())
                self.assertEqual(session.state, SessionState.STREAMING)
                operations = [c.opcode for c in link.commands]
                start = operations.index(1900)
                self.assertEqual(operations[start:start+4], [1900,1911,1220,1915])
                self.assertEqual(operations.count(1900), 1)
                self.assertEqual(session.subscribed, list(streams))

    def test_wearable_only_does_not_request_image_access(self):
        link, session = self.start((0x505,))
        session.accept(link.reply())
        self.assertEqual(session.state, SessionState.STREAMING)
        self.assertEqual([c.opcode for c in link.commands], [1000,1600,1420,1330,1490,1200,1220])
        session.stop()
        self.assertEqual(link.commands[-1].opcode, 1230)
        session.accept(link.reply())
        self.assertEqual(session.state, SessionState.CLOSED)

    def test_cleanup_failure_is_terminal_without_retry_or_later_subscriptions(self):
        for subscription_payload, subscription_status in ((b'',0), (b'',0x20000505), (b'bad',0)):
            for cleanup in ('rejected','malformed','timeout'):
                with self.subTest(subscription_status=subscription_status, payload=subscription_payload, cleanup=cleanup):
                    link, session = self.start((0x50b,0x505))
                    self.authorize(link, session)
                    session.accept(link.reply(subscription_payload, status=subscription_status))
                    self.assertEqual(link.commands[-1].opcode, 1915)
                    before = len(link.commands)
                    with self.assertRaises(EyeSessionError):
                        if cleanup == 'timeout':
                            link.poll = lambda _: SimpleNamespace(expired_requests=(link.commands[-1],))
                            session.poll(1)
                        else:
                            session.accept(link.reply(b'bad' if cleanup == 'malformed' else b'',
                                                      status=7 if cleanup == 'rejected' else 0))
                    self.assertTrue(link.closed)
                    self.assertEqual(session.state, SessionState.FAILED)
                    self.assertEqual(len(link.commands), before)
                    self.assertNotIn(0x505, session.subscribed)


if __name__ == '__main__':
    unittest.main()
