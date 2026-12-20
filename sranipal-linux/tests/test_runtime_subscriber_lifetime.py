"""Deterministic subscriber retirement races without sockets or producer I/O."""
from contextlib import ExitStack
import io
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sranipal_linux.runtime_host import _serve_subscriber
from sranipal_linux.hosted_publications import HostedPublications, NativeModulePublications


class Peer:
    def __init__(self):
        self.sent = []

    def settimeout(self, value):
        pass

    def makefile(self, mode):
        return io.BytesIO(bytes.fromhex('0053500000210000'))

    def sendall(self, payload):
        self.sent.append(payload)


class SubscriberLifetimeTests(unittest.TestCase):
    def test_slow_reader_is_bounded_and_retirement_invalidates_queued_and_inflight_events(self):
        outputs = HostedPublications()
        with outputs.subscribe() as fast, outputs.subscribe() as slow:
            total = outputs.queue_depth + 4
            for value in range(total):
                outputs.publish(value)
                generation, item = fast(0)
                self.assertEqual(item, value)
            self.assertEqual([slow(0)[1] for _ in range(outputs.queue_depth)], list(range(4, total)))
            outputs.publish(total)
            outputs.invalidate()
            self.assertFalse(outputs.is_current(generation))
            self.assertIsNone(slow(0))
            with outputs.subscribe() as new:
                self.assertIsNone(new(0))
                outputs.publish(100)
                self.assertEqual(new(0), fast(0))

    def test_native_sender_frames_only_the_latest_idle_snapshot_for_a_new_subscriber(self):
        outputs = NativeModulePublications(9)
        old, first, second = object(), object(), object()
        with patch('sranipal_linux.rust_callback_hub.RustCallbackHub') as create:
            outputs.publish(old)
            outputs.publish(first)
            create.assert_not_called()
            first_hub, second_hub = Mock(), Mock()
            create.side_effect = (first_hub, second_hub)
            outputs.serve_peer(None, lambda: True)
            first_hub.publish.assert_called_once_with(first)
            first_hub.close.assert_called_once()
            outputs.publish(old)
            outputs.invalidate()
            outputs.publish(second)
            outputs.serve_peer(None, lambda: True)
            second_hub.publish.assert_called_once_with(second)
            second_hub.close.assert_called_once()
            outputs.close()
            outputs.serve_peer(None, lambda: True)
            self.assertEqual(create.call_count, 2)

    def exercise(self, *, hosted, retire_after_lifetime_check):
        peer = Peer()
        identity = [0]
        running_calls = [0]
        fields = (bytes(20000), struct.pack('<i', 7), struct.pack('<i', 9), bytes(200))
        snapshot = SimpleNamespace(fields=fields, identity=17)
        frame = SimpleNamespace(published_monotonic_ns=100, auxiliary=b'present')

        def running(kind):
            running_calls[0] += 1
            if retire_after_lifetime_check and running_calls[0] == 1:
                # Destroy/recreate between the first lifetime check and the
                # generation capture: later generation checks all see the new
                # identity and cannot detect that this peer belongs to the old.
                identity[0] = 1
            return True

        poller = Mock()
        poller.poll.side_effect = [[], [1]]
        publications = HostedPublications()
        publications.publish(snapshot)
        with ExitStack() as stack:
            stack.enter_context(patch('sranipal_linux.runtime_host.select.poll', return_value=poller))
            file_reader = stack.enter_context(patch('sranipal_linux.runtime_host._read_output_frame', return_value=frame))
            stack.enter_context(patch('sranipal_linux.runtime_host._eye_output_parts', return_value=fields))
            _serve_subscriber(peer, 11, running, (), generation=lambda _: identity[0],
                              publications=publications if hosted else None,
                              lifetime=lambda: identity[0] == 0)
        if hosted:
            file_reader.assert_not_called()
        else:
            file_reader.assert_called_once()
        return peer.sent, fields

    def test_retired_peer_cannot_receive_successor_snapshot_or_file_frame(self):
        for hosted in (True, False):
            with self.subTest(hosted=hosted):
                sent, _ = self.exercise(hosted=hosted, retire_after_lifetime_check=True)
                self.assertEqual(sent, [bytes.fromhex('0053500000200000')])

    def test_unchanged_lifetime_still_delivers_snapshot_and_file_frame(self):
        for hosted in (True, False):
            with self.subTest(hosted=hosted):
                sent, fields = self.exercise(hosted=hosted, retire_after_lifetime_check=False)
                payload = b''.join(fields)
                self.assertEqual(sent, [bytes.fromhex('0053500000200000'),
                                        struct.pack('>Q', len(payload)) + payload])
