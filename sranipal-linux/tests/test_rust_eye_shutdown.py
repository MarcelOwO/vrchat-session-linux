"""Compare shutdown of established eye sessions using only simulated USB traffic."""
import ctypes as C
from contextlib import contextmanager
from dataclasses import dataclass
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

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.eye_session import EyeSessionError
from sranipal_linux.frame_lease import FrameLease, FrameWriterBusy
from sranipal_linux.frames import EyeData, EyeDataV2
from sranipal_linux.tobii_commands import stream_types_query
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import inner
from test_rust_eye_stream import EXE, ROOT, envelope, exchange, gaze, python_session, wire

FIRST_ID = 7
SEQUENCE = 41
CHANNEL = 3
SUBSCRIPTIONS = (0x505, 0x50b)
REQUEST_MS = 125
LIBRARY = Path(os.environ.get('SRANIPAL_TEST_LIBRARY', ROOT / 'build/native/libSRanipal.so'))


def reply(identity=FIRST_ID, *, opcode=1230, status=0, payload=b''):
    return envelope(1 << CHANNEL, inner(0x52, identity, opcode, payload, status))


def usb(data):
    return {'usb_hex': data.hex()}


@dataclass(frozen=True)
class Trial:
    name: str
    turns: tuple
    # Stream id of the request expected from each turn (None for no write).
    writes: tuple
    success: bool = False
    subscriptions: tuple = SUBSCRIPTIONS
    pre_stop_fragment: bytes = b''
    error_contains: tuple = ()


def cases():
    first = reply()
    second = reply(FIRST_ID + 1)
    stop = {'stop': True}
    late_gaze = wire(gaze(SEQUENCE + 1, 0)[0])
    return (
        Trial('reverse-order-fragmented-and-coalesced', (
            stop,
            {},  # polling with no input retains the live request
            usb(late_gaze[20:] + first[:3]),
            usb(first[3:14]),
            # Both the out-of-order reply and the live measurement are in the
            # same transport read as the current ACK. Only that ACK is owned.
            usb(first[14:] + late_gaze + second),
            usb(first + reply(FIRST_ID + 1, opcode=1220)),
            usb(envelope(2, b'other channel') + second + late_gaze),
        ), (0x50b, None, None, None, 0x505, None, None), True, pre_stop_fragment=late_gaze[:20]),
        Trial('wearable-only', (stop, usb(first)), (0x505, None), True, (0x505,)),
        Trial('device-refuses-second-unsubscribe',
              (stop, usb(first), usb(reply(FIRST_ID + 1, status=17))), (0x50b, 0x505, None),
              error_contains=('rejected', '0x505', '0x11')),
        Trial('success-status-with-unexpected-payload',
              (stop, usb(reply(payload=b'x'))), (0x50b, None), error_contains=('unexpected', 'data')),
        Trial('request-deadline-with-late-ack',
              (stop, {'elapsed_us': REQUEST_MS * 1000 + 1, **usb(first)}), (0x50b, None),
              error_contains=('timed out', '0x50b', 'unknown')),
        Trial('disconnect-after-first-ack', (stop, usb(first), {'disconnect': True}),
              (0x50b, 0x505, None), error_contains=('disconnect',)),
        Trial('short-second-write', (stop, {**usb(first), 'write_error': 'short'}),
              (0x50b, 0x505), error_contains=('write', 'unknown')),
        Trial('channel-close-failure', (stop, {**usb(first), 'channel_close_error': True}),
              (0x505, None), subscriptions=(0x505,)),
    )


@contextmanager
def python_oracle(directory, trial):
    with python_session(directory, 'wearable-only') as (service, transport):
        session = service.session
        session.subscribed = list(trial.subscriptions)
        broker = session.link.broker
        broker.timeout = REQUEST_MS / 1000
        for _ in range(1, FIRST_ID):
            previous = broker.request(stream_types_query)
            broker.accept(decode_service_message(inner(0x52, previous.message_id, previous.opcode)))

        writes = []
        channel_closes = []
        fault = {}

        def write(data, deadline):
            writes.append(data.hex())
            return len(data) - int(fault.get('write_error') == 'short')

        def close_channel(channel, deadline):
            if channel != CHANNEL or channel_closes:
                raise AssertionError('unexpected channel close')
            if fault.get('channel_close_error'):
                raise OSError('simulated channel close error')
            channel_closes.append(channel)

        transport.write = write
        transport.close_channel = close_channel

        def advance(row):
            transport.now = row['now_us']
            transport.sample = row.get('sample')
            transport.data = None if row.get('disconnect') else bytes.fromhex(row.get('usb_hex', ''))
            writes.clear()
            fault.clear()
            fault.update(row)
            error = None
            frames = ()
            try:
                if row.get('stop'):
                    service.stop()
                else:
                    frames = service.step(transport.seconds() + .25)
            except (EyeSessionError, OSError) as exc:
                error = str(exc)
            state = service.state.value
            return dict(shutdown='waiting' if state == 'stopping' else state,
                        sequences=[frame.frame_sequence for frame in frames],
                        writes=writes.copy(), frames_published=service.runtime.frames_published,
                        channel_closed=bool(channel_closes), transport_closed=transport.closed,
                        error=error)
        yield advance


@contextmanager
def native_driver(directory, trial):
    command = [EXE, '--channel', str(CHANNEL), '--frame-dir', directory, '--association', 'wearable-only',
               '--subscribed-streams', ','.join(hex(stream) for stream in trial.subscriptions),
               '--next-request-id', str(FIRST_ID), '--request-timeout-ms', str(REQUEST_MS),
               '--shutdown-timeout-ms', '1000']
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as child:
        try:
            yield lambda row: exchange(child, row)
            child.stdin.close()
            expected = 0 if trial.success else 1
            actual = child.wait(timeout=5)
            if actual != expected:
                raise AssertionError(f'expected exit {expected}, got {actual}: {child.stderr.read()}')
        finally:
            if child.poll() is None:
                child.kill()


def sdk_snapshot(sdk):
    status = C.c_int32()
    if sdk.GetStatus(0, C.byref(status)) != 0:
        raise AssertionError('lost eye SDK initialization')
    results = []
    for getter, frame in ((sdk.GetEyeData, EyeData()), (sdk.GetEyeData_v2, EyeDataV2())):
        code = getter(C.byref(frame))
        results.append([code, frame.frame_sequence if code == 0 else None])
    return {'eye_status': status.value, 'getters_v1_v2': results}


@enrolled_eye_sdk
def run(check, fixture, directory, trial):
    # Eliminate host discovery, user configuration and any SDK autostart.
    env = {key: value for key, value in os.environ.items() if not key.startswith('SRANIPAL_')}
    env.update(SRANIPAL_LINUX_FRAME_DIR=str(directory), SRANIPAL_LINUX_HID_NODE='frame')
    with patch.dict(os.environ, env, clear=True), fixture(directory, trial) as step:
        sdk = C.CDLL(str(LIBRARY))
        base = time.monotonic_ns() // 1000 - 5000
        ready = step({'now_us': base, 'sample': [base, base - 12000, base],
                      **usb(wire(gaze(SEQUENCE, 0)[0]) + trial.pre_stop_fragment)})
        check.assertEqual(ready['sequences'], [SEQUENCE])
        for kind in (0, 2):
            check.assertEqual(sdk.Initial(kind, None), 0)
        try:
            active = {'eye_status': 2, 'getters_v1_v2': [[0, SEQUENCE], [0, SEQUENCE]]}
            unavailable = {'eye_status': 0, 'getters_v1_v2': [[13, None], [13, None]]}
            before = sdk_snapshot(sdk)
            check.assertEqual(before, active)
            after = []
            request_id = FIRST_ID
            outbound = []
            for i, (turn, stream) in enumerate(zip(trial.turns, trial.writes, strict=True)):
                row = turn.copy()
                row['now_us'] = base + 100 + row.pop('elapsed_us', 100 * i)
                result = step(row)
                terminal = i == len(trial.turns) - 1
                state = ('closed' if trial.success else 'failed') if terminal else 'waiting'
                check.assertEqual(result['shutdown'], state, result)
                check.assertEqual(bool(result['error']), state == 'failed', result)
                check.assertEqual(result['transport_closed'], terminal)
                check.assertEqual(result['channel_closed'], state == 'closed')
                check.assertEqual((result['frames_published'], result['sequences']), (1, []))
                writes = result['writes']
                check.assertEqual(len(writes), int(stream is not None))
                if stream is not None:
                    data = bytes.fromhex(writes[0])
                    check.assertEqual(struct.unpack_from('<II', data), (CHANNEL, len(data) - 8))
                    message = decode_service_message(data[8:], backend='python')
                    check.assertEqual((message.message_id, message.opcode, message.payload),
                                      (request_id, 1230, struct.pack('>BII', 2, 4, stream)))
                    request_id += 1
                    outbound.append(writes[0])
                snapshot = sdk_snapshot(sdk)
                check.assertEqual(snapshot, unavailable if terminal else active)
                after.append(snapshot)
                if terminal:
                    check.assertFalse((directory / 'eye.frame').exists())
                    with FrameLease(('eye',), directory=directory):
                        pass
                else:
                    with check.assertRaises(FrameWriterBusy):
                        with FrameLease(('eye',), directory=directory):
                            pass
            for marker in trial.error_contains:
                check.assertIn(marker, result['error'].lower())
            return dict(scenario=trial.name, first_request_id=FIRST_ID, writes_hex=outbound,
                        stop_turns=len(after), terminal_state=state, channel_closed=result['channel_closed'],
                        transport_closed=result['transport_closed'], sdk_before=before,
                        sdk_waiting_reads=sum(s == active for s in after), sdk_after=after[-1]), result['error']
        finally:
            for kind in (0, 2):
                sdk.Release(kind)


def compare(check, trial):
    with tempfile.TemporaryDirectory(prefix='srl-eye-shutdown-') as temp:
        root = Path(temp)
        python, python_error = run(check, python_oracle, root / 'python', trial)
        rust, rust_error = run(check, native_driver, root / 'rust', trial)
        check.assertEqual(rust, python)
        if python_error is not None:
            rust['terminal_errors'] = {'python': python_error, 'rust': rust_error}
        return rust


@unittest.skipUnless(EXE.is_file() and LIBRARY.is_file(), 'build the Rust stream driver and C SDK')
class ShutdownTests(unittest.TestCase):
    def test_shutdown_matches_python_and_registered_sdk(self):
        for trial in cases():
            with self.subTest(trial=trial.name):
                compare(self, trial)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(dict(scope='Established session with simulated USB and the Linux C SDK in frame-reader mode.',
                              hardware_tested=False, sdk_getter_versions=[1, 2],
                              trials=[compare(unittest.TestCase(), t) for t in cases()]), indent=2))
    else:
        unittest.main()
