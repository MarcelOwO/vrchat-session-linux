"""Compare tracker-reported rate and SDK gaze across the eye subscription boundary."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from sranipal_linux.advanced_frequency import save_frequency
from sranipal_linux.eye_service import EyeService
from sranipal_linux.eye_session import EyeSession
from sranipal_linux.tobii_link import ServiceLink
from test_advanced_frequency import pairs
from test_eye_service_integration import FakeTransport, inner
from test_eye_session import tracker_property, uint, unit
from test_rust_eye_stream import envelope, exchange, gaze
from test_rust_startup_frequency import CAPABLE, SELECT, TRACE
from test_rust_wearable_startup import LIBRARY, sdk_frames


def fixed(hz):
    return struct.pack('>BIi', 3, 4, int(hz * 65536))


def compare(check, replace_on_subscribe):
    with tempfile.TemporaryDirectory(prefix='srl-rate-notifications-') as tmp, ExitStack() as stack:
        ref, native = Path(tmp) / 'python', Path(tmp) / 'rust'
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(XDG_STATE_HOME=tmp, XDG_RUNTIME_DIR=tmp, SRANIPAL_LINUX_WIRE='python',
                   SRANIPAL_LINUX_FRAME_DIR=str(ref), SRANIPAL_LINUX_HID_NODE='frame')
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        save_frequency('serial', 90)
        child = stack.enter_context(subprocess.Popen(
            [TRACE, '--startup-wearable', '--restore-frequency', '--channel', '3', '--frame-dir', native],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        stack.callback(lambda: child.kill() if child.poll() is None else None)
        now = time.monotonic_ns() // 1000 - 10_000
        clock = lambda: now / 1e6
        usb = FakeTransport()
        usb.read_tracker_clock_ctrl1 = lambda deadline: now - 12_000
        link = ServiceLink(usb, platform_channel=3, backend='python', clock=clock)
        link.open_platform_channel(clock()+1)
        session = EyeSession(link, response_profile='platform-service', streams=(0x505,),
                             expected_unit_serial='serial', persist_advanced_frequency=True)
        service = stack.enter_context(EyeService(session, association='wearable-only', clock_method='ctrl1',
                                                sync_interval=1., clock=clock, clock_ns=lambda: now*1000))
        service.start()
        sent = 0
        snapshots = []
        sdk_sequences = []

        def turn(data=None, *, first_gaze=False):
            nonlocal sent, now
            now += 10
            inputs = {'now_us': now}
            frames = ()
            if data is not None:
                inputs['usb_hex'] = data.hex()
                if first_gaze:
                    inputs['sample'] = [now, now-12_000, now]
                usb.reads.append(data)
                frames = service.step(clock()+.2)
            row = exchange(child, inputs)
            check.assertIsNone(row.get('error'), row)
            check.assertEqual(row.get('writes', []), [buf.hex() for buf in usb.writes[sent:]])
            sent = len(usb.writes)
            check.assertEqual(row['notified_output_frequency'], session.notified_output_frequency)
            check.assertEqual(row['rejected_frequency_notifications'], session.rejected_tracker_notifications)
            check.assertEqual(row['sequences'], [frame.frame_sequence for frame in frames])
            return row

        def response(op, body=b''):
            identity, current = session.pending
            check.assertEqual(current, op)
            return inner(0x52, identity, op, body)

        def notice(op, body, *, kind=0x4e, status=0):
            # Use a live request ID while possible to catch accidental reply matching.
            identity = session.pending[0] if session.pending else 0
            return inner(kind, identity, op, body, status)

        def observe(label, row, hz, rejected, sequence=None):
            check.assertEqual((row['notified_output_frequency'], row['rejected_frequency_notifications']), (hz, rejected))
            check.assertEqual((session.notified_output_frequency, session.rejected_tracker_notifications), (hz, rejected))
            if sequence is not None:
                check.assertEqual(row['sequences'], [sequence])
                check.assertEqual(sdk_frames(check, native, sequence), sdk_frames(check, ref, sequence))
                sdk_sequences.append(sequence)
            snapshots.append(dict(step=label, reported_hz=hz, rejected=rejected, sdk_sequence=sequence))

        observe('new session', turn(), None, 0)
        turn(envelope(8, response(1000, uint(65544))))
        early = notice(1640, fixed(119.5))
        wrong_kind = notice(1680, pairs((7, 44))[18:], kind=0x53)
        observe('Q16 notification pending access reply', turn(envelope(8, early+wrong_kind)), 119.5, 0)
        for op, body in ((1600, uint(0)*3), (1420, unit()), (1330, tracker_property()),
                         (1490, tracker_property(8, b'false')), (1670, CAPABLE.body), (1670, SELECT.body)):
            turn(envelope(8, response(op, body)))
        check.assertEqual(session.pending[1], 1660)
        bad = notice(1680, pairs((5, 90))[18:-1])
        observe('truncated advanced notification', turn(envelope(8, bad)), 119.5, 1)
        observed = notice(1680, pairs((38, 60))[18:])
        row = turn(envelope(8, observed))
        observe('advanced notification during set', row, 60., 1)
        check.assertEqual(row['startup_frequency']['outcome'], 'write_pending')
        check.assertEqual(row['pending'], list(session.pending))
        row = turn(envelope(8, response(1660)))
        observe('set acknowledged at a different observed rate', row, 60., 1)
        check.assertEqual(row['startup_frequency']['outcome'], 'applied')
        before = notice(1640, fixed(89.75)) + gaze(70, 0)[0].encode()
        after = notice(1680, pairs((0, 91))[18:]) if replace_on_subscribe else b''
        raw = before + response(1220) + after + gaze(71, 0)[0].encode()
        at_handoff = 91. if replace_on_subscribe else 89.75
        observe('subscription accepted and first gaze', turn(envelope(8, raw), first_gaze=True), at_handoff, 1, 71)

        # Complete one notification over two bulk reads. The first fragment cannot change the observation.
        advanced = envelope(8, notice(1680, pairs((0xffffffff, 0x01000003))[18:]))
        observe('partial advanced notification', turn(advanced[:14]), at_handoff, 1)
        # Advanced Hz is delivered in the source callback as a binary32 float.
        observe('advanced Hz rounded to binary32', turn(advanced[14:]), 16777220., 1)
        invalid = notice(1640, fixed(72), status=7) + notice(1640, uint(60)) + notice(1680, fixed(90))
        ignored = notice(1640, fixed(42), kind=0x53) + notice(1640, fixed(55), kind=0x52)
        observe('errors and other message types during gaze',
                turn(envelope(8, invalid + ignored + gaze(72, 0)[0].encode())), 16777220., 4, 72)
        last = notice(1680, pairs((1, 90))[18:]) + notice(1640, fixed(59.25))
        observe('last valid notification in one read', turn(envelope(8, last + gaze(73, 0)[0].encode())), 59.25, 4, 73)

        now += 10
        service.stop()
        row = exchange(child, dict(now_us=now, stop=True))
        check.assertEqual(row['writes'], [buf.hex() for buf in usb.writes[sent:]])
        ignored_on_stop = envelope(8, notice(1640, fixed(40)) + notice(1680, b'bad'))
        now += 10
        usb.reads.append(ignored_on_stop)
        service.step(clock()+.2)
        row = exchange(child, dict(now_us=now, usb_hex=ignored_on_stop.hex()))
        observe('notifications during pending unsubscribe', row, 59.25, 4)
        tail = envelope(8, response(1230))
        usb.reads.append(tail)
        service.step(clock()+.2)
        row = exchange(child, dict(now_us=now+10, usb_hex=tail.hex()))
        check.assertEqual(row['shutdown'], 'closed')
        observe('session closed', row, None, 4)
        check.assertTrue(usb.closed and row['transport_closed'])
        child.stdin.close()
        check.assertEqual(child.wait(timeout=3), 0)
        return dict(replace_on_subscribe=replace_on_subscribe, sdk_sequences=sdk_sequences, observations=snapshots)


@unittest.skipUnless(TRACE.is_file() and LIBRARY.is_file(), 'Build the Rust eye stream and C SDK')
class FrequencyNotificationTests(unittest.TestCase):
    def test_tracker_notifications_across_subscription(self):
        for replace in (False, True):
            with self.subTest(replace_on_subscribe=replace):
                compare(self, replace)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(dict(scope='Simulated USB tracker notifications and both eye SDK getters',
                              hardware_tested=False, standalone_sha256=hashlib.sha256(TRACE.read_bytes()).hexdigest(),
                              runs=[compare(unittest.TestCase(), replace) for replace in (False, True)]), indent=2))
    else:
        unittest.main()
