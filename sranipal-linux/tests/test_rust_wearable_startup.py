"""Replay an open platform channel through wearable startup, SDK reads and shutdown."""
import ctypes as C
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.eye_service import EyeService
from sranipal_linux.eye_session import EyeSession, EyeSessionError
from sranipal_linux.frames import EyeData, EyeDataV2
from sranipal_linux.tobii_commands import stream_types_query
from sranipal_linux.tobii_link import ServiceLink
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import FakeTransport, inner
from test_eye_session import uint
from test_rust_eye_shutdown import LIBRARY
from test_rust_eye_startup_metadata import DEFAULTS
from test_rust_eye_stream import EXE, envelope, exchange, gaze, wire

CHANNEL = 3
FIRST_ID = 7


@enrolled_eye_sdk
def sdk_frames(check, directory, sequence):
    result = {}
    sdk = C.CDLL(str(LIBRARY))
    with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(directory)), ExitStack() as stack:
        for kind, getter, data in ((0, sdk.GetEyeData, EyeData()), (2, sdk.GetEyeData_v2, EyeDataV2())):
            check.assertEqual(sdk.Initial(kind, None), 0)
            stack.callback(sdk.Release, kind)
            check.assertEqual(getter(C.byref(data)), 0)
            check.assertEqual(data.frame_sequence, sequence)
            result[str(kind)] = hashlib.sha256(bytes(data)).hexdigest()
    return result


def projected(session, opcode):
    if opcode == 1420:
        return session.unit_info
    if opcode == 1330:
        return session.tracker_properties
    if opcode == 1490:
        return dict(fields=[list(field) for field in session.tracker_state_result.fields],
                    power_save_active=session.power_save_active, device_paused=session.device_paused,
                    calibration_active=session.device_calibration_active)
    if opcode == 1200:
        return list(session.device_properties['stream_types'])
    raise AssertionError(opcode)


@enrolled_eye_sdk
def compare(check, directory, *, catalogue=False, reject=False):
    reference, native = directory / 'python', directory / 'rust'
    selected = (1, 2, 15) if catalogue else ()
    command = [EXE, '--channel', str(CHANNEL), '--frame-dir', native, '--association', 'wearable-only', '--startup-wearable',
               '--expected-unit-serial', 'serial', '--next-request-id', str(FIRST_ID)]
    if catalogue:
        command += ['--discover-stream-types', '--wearable-fields', ','.join(map(str, selected))]
    env = {name: value for name, value in os.environ.items() if not name.startswith('SRANIPAL_')}
    env.update(SRANIPAL_LINUX_FRAME_DIR=str(reference), SRANIPAL_LINUX_HID_NODE='frame')
    with patch.dict(os.environ, env, clear=True), ExitStack() as stack:
        child = stack.enter_context(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                     stderr=subprocess.PIPE, text=True))
        stack.callback(lambda: child.kill() if child.poll() is None else None)
        now = time.monotonic_ns() // 1000 - 10_000
        reference_now = now
        clock_duration_us = 100 if catalogue and not reject else 0
        transport = FakeTransport()

        def read_clock(deadline):
            nonlocal reference_now
            reference_now = now + clock_duration_us
            return now + clock_duration_us // 2 - 12_000

        transport.read_tracker_clock_ctrl1 = read_clock
        clock = lambda: reference_now / 1e6
        link = ServiceLink(transport, platform_channel=CHANNEL, backend='python', clock=clock)
        link.open_platform_channel(clock() + 1)
        for _ in range(1, FIRST_ID):
            prior = link.broker.request(stream_types_query)
            link.broker.accept(decode_service_message(inner(0x52, prior.message_id, prior.opcode)))
        session = EyeSession(link, response_profile='platform-service', expected_unit_serial='serial',
                             streams=(0x505,), stream_fields={0x505: selected}, discover_stream_types=catalogue)
        service = stack.enter_context(EyeService(session, association='wearable-only', clock_method='ctrl1', sync_interval=1.,
                                                 clock=clock, clock_ns=lambda: reference_now * 1000))
        sent = 0
        writes = []

        def turn(**kwargs):
            nonlocal sent
            row = exchange(child, dict(now_us=now, **kwargs))
            outgoing = transport.writes[sent:]
            check.assertEqual(row.get('writes', []), [raw.hex() for raw in outgoing], row)
            writes.extend(outgoing)
            sent += len(outgoing)
            return row

        def poll(data, deadline_us=None):
            nonlocal reference_now
            reference_now = now
            transport.reads.append(data)
            return service.step(clock() + .2 if deadline_us is None else deadline_us / 1e6)

        service.start()
        current = turn()
        check.assertEqual(current['startup'], 'waiting')
        metadata = {}
        samples = {}
        tail = wire(gaze(42, 0)[0])
        order = [1000, 1600, 1420, 1330, 1490] + ([1200] if catalogue else []) + [1220]
        for index, opcode in enumerate(order):
            identity = FIRST_ID + index
            check.assertEqual(current['pending'], [identity, opcode])
            request = decode_service_message(writes[-1][8:], backend='python')
            check.assertEqual((request.message_id, request.opcode), (identity, opcode))
            status = 7 if reject and opcode == 1220 else 0
            envelope_bytes = envelope(1 << CHANNEL, inner(0x52, identity, opcode, DEFAULTS[opcode], status))
            now += 10
            check.assertFalse(poll(envelope_bytes[:5]))
            half = turn(usb_hex=envelope_bytes[:5].hex())
            check.assertEqual(half['pending'], [identity, opcode])
            fragment = envelope_bytes[5:]
            now += 10
            extra = {}
            if opcode == 1220:
                # The second tracking message straddles the handoff's USB read.
                fragment += wire(gaze(41, 0)[0]) + tail[:15]
                if not reject:
                    extra['sample'] = [now, now + clock_duration_us // 2 - 12_000, now + clock_duration_us]
                    if clock_duration_us:
                        extra['deadline_us'] = now + clock_duration_us
            if status:
                with check.assertRaises(EyeSessionError):
                    poll(fragment)
                current = turn(usb_hex=fragment.hex())
                check.assertEqual(current['startup'], 'failed')
                check.assertTrue(current['transport_closed'] and transport.closed)
                check.assertFalse((native / 'eye.frame').exists() or (reference / 'eye.frame').exists())
                break
            frames = poll(fragment, extra.get('deadline_us'))
            current = turn(usb_hex=fragment.hex(), **extra)
            if opcode in (1420, 1330, 1490, 1200):
                check.assertEqual(current['metadata_opcode'], opcode)
                expected = projected(session, opcode)
                check.assertEqual(current['metadata'], expected)
                metadata[str(opcode)] = expected
            if opcode == 1220:
                check.assertEqual(current['startup'], 'streaming')
                check.assertEqual(current['sequences'], [f.frame_sequence for f in frames])
                check.assertEqual(current['sequences'], [41])
                samples[41] = sdk_frames(check, native, 41)
                check.assertEqual(samples[41], sdk_frames(check, reference, 41))
                check.assertEqual(reference_now, now + clock_duration_us)
                now += clock_duration_us

        if not reject:
            now += 10
            frames = poll(tail[15:])
            current = turn(usb_hex=tail[15:].hex())
            check.assertEqual(current['sequences'], [f.frame_sequence for f in frames])
            check.assertEqual(current['sequences'], [42])
            samples[42] = sdk_frames(check, native, 42)
            check.assertEqual(samples[42], sdk_frames(check, reference, 42))
            sdk = C.CDLL(str(LIBRARY))
            for kind in (0, 2):
                check.assertEqual(sdk.Initial(kind, None), 0)
                stack.callback(sdk.Release, kind)
            now += 10
            service.stop()
            current = turn(stop=True)
            check.assertEqual(current['shutdown'], 'waiting')
            request = decode_service_message(writes[-1][8:], backend='python')
            check.assertEqual((request.message_id, request.opcode), (FIRST_ID + len(order), 1230))
            raw_ack = envelope(1 << CHANNEL, inner(0x52, request.message_id, 1230))
            now += 10
            poll(raw_ack)
            current = turn(usb_hex=raw_ack.hex())
            check.assertEqual(current['shutdown'], 'closed')
            check.assertTrue(current['channel_closed'] and current['transport_closed'] and transport.closed)
            check.assertFalse((native / 'eye.frame').exists() or (reference / 'eye.frame').exists())
            for frame_dir in (reference, native):
                with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(frame_dir)):
                    check.assertEqual(sdk.GetEyeData(C.byref(EyeData())), 13)
                    check.assertEqual(sdk.GetEyeData_v2(C.byref(EyeDataV2())), 13)
            order.append(1230)
        check.assertEqual(child.wait(timeout=4), int(reject))
        return dict(catalogue=catalogue, selected_fields=selected, request_ids=list(range(FIRST_ID, FIRST_ID+len(order))),
                    opcodes=order, wire_sha256=hashlib.sha256(b''.join(writes)).hexdigest(),
                    metadata=metadata, sdk_frame_sha256=samples,
                    first_clock_ended_at_turn_deadline=bool(clock_duration_us),
                    registered_getters_after_shutdown=None if reject else [13, 13],
                    outcome='subscription_rejected' if reject else 'acknowledged_shutdown')


def access_required(check, directory):
    command = [EXE, '--channel', str(CHANNEL), '--frame-dir', directory,
               '--association', 'wearable-only', '--startup-wearable']
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True) as child:
        try:
            rows = [exchange(child, {'now_us': 100})]
            for identity, opcode, payload in ((1, 1000, DEFAULTS[1000]), (2, 1600, uint(1)+uint(7)+uint(0))):
                check.assertEqual(rows[-1]['pending'], [identity, opcode])
                raw = envelope(1 << CHANNEL, inner(0x52, identity, opcode, payload))
                rows.append(exchange(child, {'now_us': 100 + identity, 'usb_hex': raw.hex()}))
            check.assertEqual(rows[-1]['startup'], 'access_required')
            check.assertEqual(rows[-1]['writes'], [])
            check.assertTrue(rows[-1]['transport_closed'])
            check.assertFalse((directory / 'eye.frame').exists())
            check.assertEqual(child.wait(timeout=4), 1)
            opcodes = [decode_service_message(bytes.fromhex(raw)[8:], backend='python').opcode
                       for row in rows for raw in row['writes']]
            check.assertEqual(opcodes, [1000, 1600])
            return dict(opcodes=opcodes, outcome='access_required')
        finally:
            if child.poll() is None:
                child.kill()


def verify(check):
    with tempfile.TemporaryDirectory(prefix='srl-wearable-startup-') as temporary:
        root = Path(temporary)
        trials = [compare(check, root / name, catalogue=discover, reject=reject)
                  for name, discover, reject in [('gaze', False, False), ('catalogue', True, False),
                                                 ('refused', True, True)]]
        return trials + [access_required(check, root / 'access-required')]


@unittest.skipUnless(EXE.is_file() and LIBRARY.is_file(), 'Build the Rust stream driver and C SDK')
class WearableStartupTests(unittest.TestCase):
    def test_open_channel_to_both_eye_sdk_versions_and_acknowledged_stop(self):
        verify(self)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        binaries = {'stream': EXE, 'sdk': LIBRARY}
        print(json.dumps(dict(scope='Simulated open platform USB channel, Python EyeService, standalone Rust driver and C SDK eye getters.',
                              hardware_tested=False,
                              sha256={name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in binaries.items()},
                              trials=verify(unittest.TestCase())), indent=2))
    else:
        unittest.main()
