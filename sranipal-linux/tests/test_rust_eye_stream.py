"""Drive an established eye session with identical simulated USB reads and clock exchanges."""
import ctypes as C
from contextlib import contextmanager
from dataclasses import asdict
import errno
import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from sranipal_linux.eye_service import EyeService, EyeServiceState
from sranipal_linux.eye_session import EyeSession, SessionState
from sranipal_linux.frame_lease import FrameLease, FrameWriterBusy
from sranipal_linux.frames import EyeData, EyeDataV2, EYE_IMAGE_END, EYE_LEGACY_VALUES_END
from sranipal_linux.gaze_filter import GazeSmoother
from sranipal_linux.tobii_link import ServiceLink
from sranipal_linux.usb_transport import EyeUsbDisconnected
from test_eye_service_integration import inner
from test_rust_eye_replay import ASSETS, FRAME_HEADER, FRAME_SIZE, ROOT, compare_payload, gaze, image, sdk_final

EXE = ROOT / 'rust/target/release/sranipal-eye-stream'
MODES = ('wearable-only', 'htc-buffer', 'latest-image', 'matching-frame-id')
COUNTERS = ('frames_published', 'streaming_wearable_events', 'streaming_image_events',
            'unsynchronized_measurements', 'clock_age_dropped_measurements')


def envelope(mask, body):
    return struct.pack('<II', mask, len(body) + 8) + body


def wire(message):
    raw = message.encode()
    # A different USB channel interrupts the selected inner message.
    return envelope(8, raw[:17]) + envelope(2, b'other channel') + envelope(8, raw[17:])


def steps(mode, base):
    camera = mode != 'wearable-only'

    def blocks(at, data, clock=None):
        # Split both the outer header and the selected inner messages. Each
        # turn supplies exactly one read within the endpoint's 16 KiB URB size.
        fragments = [data[:3]] + [data[i:i+16000] for i in range(3, len(data), 16000)]
        for i, frag in enumerate(fragments):
            # A completed sample consumes part of the first turn.
            elapsed = clock[2] - clock[0] if i and clock else 0
            yield {'now_us': base + at + i + elapsed, 'sample': clock if not i else None,
                   'usb_hex': frag.hex()}

    def measurement(n):
        return wire(gaze(n, 0)[0])

    def eyes(n, phase):
        return b''.join(wire(image(side, n, phase)[0]) for side in (1, 0))

    def sample(at, elapsed, offset):
        return [base+at, base+at+elapsed//2-offset, base+at+elapsed]

    yield from blocks(0, measurement(101), sample(0, 6001, 23_000))
    if camera:
        yield from blocks(7500, eyes(102, 1))
    yield from blocks(9000, envelope(8, inner(0x4e, 77, 0x7f01, b'host-owned')))
    yield from blocks(106_400, measurement(102), sample(106_400, 42, 12_345))
    if mode in ('htc-buffer', 'latest-image'):
        # Repeated views still advance both expression histories through warmup.
        for i in range(25):
            yield from blocks(108_000+i*600, measurement(103+i))
    # Last fragment arrives on the inclusive age boundary and then one us beyond.
    yield from blocks(136_441, measurement(128))
    yield {'now_us':base+136_443, 'sample':None, 'usb_hex':measurement(129).hex()}
    if camera:
        yield from blocks(145_000, eyes(131, 2))
    # Although accepted, this longer sample loses to the old sample in the
    # estimator. The old selection is still stale.
    yield from blocks(206_500, measurement(130), sample(206_500, 650, 34_567))
    # Refresh selects a different offset. The first recovered frame has to
    # include the image pair that arrived during the preceding stale interval.
    yield from blocks(307_300, measurement(131), sample(307_300, 2, 31_234))


class Transport:
    def __init__(self):
        self.now = 0
        self.sample = self.data = None
        self.closed = False

    def seconds(self):
        return self.now / 1_000_000

    def read_tracker_clock_ctrl1(self, deadline):
        before, device, after = self.sample
        if before != self.now or after >= round(deadline * 1e6):
            raise AssertionError('clock exchange outside current turn')
        self.now = after
        self.sample = None
        return device

    def read(self, deadline):
        if self.data is None:
            raise EyeUsbDisconnected(errno.ENODEV, 'simulated USB disconnect')
        data, self.data = self.data, None
        return data

    def close(self):
        self.closed = True


@contextmanager
def python_session(directory, mode, *, gaze_parameters=False, sync_interval=.1,
                   max_clock_age=.03, max_image_age=None, max_match_age=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
    env["SRANIPAL_LINUX_ASSETS"] = str(ASSETS)
    env.update(SRANIPAL_LINUX_FRAME_DIR=str(directory), SRANIPAL_LINUX_HID_NODE='frame')
    with patch.dict(os.environ, env, clear=True):
        transport = Transport()
        link = ServiceLink(transport, platform_channel=3, backend='python', clock=transport.seconds)
        session = EyeSession(link, response_profile='platform-service')
        # The test begins at the same ownership boundary as the Rust driver.
        link.platform_channel_open = True
        session.state = SessionState.STREAMING
        session.subscribed = [0x505, 0x50b] if mode != 'wearable-only' else [0x505]
        service = EyeService(session, association=mode, sync_interval=sync_interval, max_clock_age=max_clock_age,
                             max_image_age=max_image_age, max_match_age=max_match_age,
                             gaze_smoother=GazeSmoother() if gaze_parameters else None,
                             gaze_clock=(lambda: (transport.now // 1000) / 1000) if gaze_parameters else None,
                             clock_method='ctrl1', clock=transport.seconds,
                             clock_ns=lambda: transport.now*1000, publish_eye_image=mode != 'wearable-only')
        service.runtime.activate_output()
        service.state = EyeServiceState.STREAMING
        try:
            yield service, transport
        finally:
            service.close()


def exchange(child, command):
    child.stdin.write(json.dumps(command) + '\n')
    child.stdin.flush()
    if not select.select([child.stdout], [], [], 8)[0]:
        raise TimeoutError('native stream did not acknowledge the turn')
    line = child.stdout.readline()
    if not line:
        child.wait(timeout=2)
        raise AssertionError(f'native stream exited {child.returncode}: {child.stderr.read()}')
    return json.loads(line)


def payload(directory):
    raw = (directory / 'eye.frame').read_bytes()
    magic, kind, size, stamp = FRAME_HEADER.unpack_from(raw)
    if (magic, kind, size) != (b'SRLINUX1', 2, len(raw)-FRAME_HEADER.size):
        raise AssertionError('invalid SDK frame header')
    return raw[FRAME_HEADER.size:], stamp


def run_case(check, mode, library):
    with tempfile.TemporaryDirectory(prefix='srl-eye-stream-') as temp:
        root = Path(temp)
        python_dir, native_dir = root/'python', root/'rust'
        command = [EXE, '--frame-dir', native_dir, '--association', mode, '--channel', '3',
                   '--sync-interval-ms', '100', '--max-clock-age-ms', '30']
        if mode != 'wearable-only':
            command.extend(['--assets', ASSETS])
        with python_session(python_dir, mode) as (service, transport), subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True) as child:
            frames, images, controls = [], [], []
            exact = 0
            fractional_eyelids = 0
            max_error = 0.
            sdk = None
            try:
                base = time.monotonic_ns()//1000 - 230_000
                for turn in steps(mode, base):
                    transport.now = turn['now_us']
                    transport.sample = turn['sample']
                    transport.data = bytes.fromhex(turn['usb_hex'])
                    emitted = service.step(transport.seconds() + .08)
                    check.assertIsNone(transport.sample, 'Python missed a clock exchange')
                    check.assertIsNone(transport.data, 'Python missed a USB read')
                    headers = []
                    for event in service.session.drain_auxiliary_events():
                        m = event.message
                        headers.append([m.message_type, m.message_id, m.channel, m.opcode, m.status])
                    ack = exchange(child, turn)
                    controls.extend(headers)
                    check.assertEqual(ack['controls'], headers)
                    check.assertEqual(ack['sequences'], [f.frame_sequence for f in emitted])
                    check.assertEqual(ack['offset_us'], service.session.time_sync.offset)
                    convergence = service.runtime.latest_convergence
                    check.assertEqual(ack['wearable_convergence'], asdict(convergence) if convergence else None)
                    for field in COUNTERS:
                        expected = getattr(service.runtime if field == 'frames_published' else service, field)
                        check.assertEqual(ack[field], expected, field)
                    if not emitted:
                        continue
                    check.assertEqual(len(emitted), 1)
                    frames.extend(ack['sequences'])
                    ref, _ = payload(python_dir)
                    current, stamp = payload(native_dir)
                    exact += current == ref
                    max_error = max(max_error, compare_payload(check, current, ref[:FRAME_SIZE], ref[FRAME_SIZE:]))
                    if mode != 'wearable-only':
                        pixels = current[FRAME_SIZE+EYE_LEGACY_VALUES_END:FRAME_SIZE+EYE_IMAGE_END]
                        digest = hashlib.sha256(pixels).hexdigest()
                        if not images or digest != images[-1]:
                            images.append(digest)
                        verbose = EyeDataV2.from_buffer_copy(current).verbose
                        fractional_eyelids += all(.05 < eye.openness < .95 for eye in (verbose.left, verbose.right))
                continuous = mode in ('htc-buffer', 'latest-image')
                expected = (list(range(102, 129)) + [131] if continuous else
                            [102, 131] if mode == 'matching-frame-id' else [102, 128, 131])
                check.assertEqual(frames, expected)
                check.assertEqual(controls, [[0x4e, 77, 0, 0x7f01, 0]])
                check.assertEqual([ack[key] for key in COUNTERS[1:]],
                                  [31 if continuous else 6, 0 if mode == 'wearable-only' else 4, 1, 2])
                if continuous:
                    check.assertGreater(fractional_eyelids, 0)
                if images:
                    check.assertNotEqual(images[0], images[-1])
                else:
                    check.assertEqual(exact, len(frames))
                if library:
                    sdk = C.CDLL(library)
                    with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(native_dir)):
                        # Some fixture timestamps lead real time by a few ms.
                        ahead = stamp / 1e9 - time.monotonic()
                        if ahead > 0:
                            check.assertLess(ahead, .5)
                            time.sleep(ahead)
                        sdk_final(check, sdk, current, bool(images))
                with check.assertRaises(EyeUsbDisconnected):
                    service.step(transport.seconds() + .08)
                final = exchange(child, {'disconnect':True})
                check.assertTrue(final['disconnected'])
                check.assertEqual(final['frames_published'], len(frames))
                check.assertTrue(transport.closed)
                for directory in (native_dir, python_dir):
                    check.assertFalse((directory/'eye.frame').exists())
                    with FrameLease(('eye',), directory=directory):
                        pass
                if sdk is not None:
                    with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(native_dir)):
                        check.assertEqual(sdk.GetEyeData(C.byref(EyeData())), 13)
                        check.assertEqual(sdk.GetEyeData_v2(C.byref(EyeDataV2())), 13)
                child.stdin.close()
                check.assertEqual(child.wait(timeout=4), 0)
            finally:
                if child.poll() is None:
                    child.kill()
                if sdk is not None:
                    for kind in (0, 2):
                        sdk.Release(kind)
            return dict(association=mode, sequences=frames, byte_identical_payloads=exact,
                        max_prediction_abs_difference=max_error, distinct_image_sha256=images,
                        fractional_binocular_eyelid_frames=fractional_eyelids,
                        offsets_us=[12345,31234], unsynchronized_drops=ack['unsynchronized_measurements'],
                        stale_drops=ack['clock_age_dropped_measurements'], forwarded_control_headers=controls,
                        sdk_versions_checked=[1,2] if library else [], disconnect_released_both_writers=True)


@unittest.skipUnless(EXE.is_file(), 'Build sranipal-eye-stream first')
class EyeStreamTests(unittest.TestCase):
    def test_wearable_startup_owns_the_frame_writer_before_the_first_command(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            path = directory / 'eye.frame'
            command = [EXE, '--frame-dir', directory, '--startup-wearable', '--channel', '3']
            with FrameLease(('eye',), directory=directory) as existing:
                existing(EyeDataV2())
                prior = path.read_bytes()
                busy = subprocess.run(command, input='{"now_us":1000}\n', capture_output=True,
                                      text=True, timeout=4)
                self.assertEqual(busy.returncode, 1)
                failure = json.loads(busy.stdout)
                self.assertEqual((failure['startup'], failure['writes']), ('failed', []))
                self.assertTrue(failure['transport_closed'])
                self.assertIn('writer', failure['error'])
                self.assertEqual(path.read_bytes(), prior)
            for abort in ('eof', 'signal'):
                with self.subTest(abort=abort), subprocess.Popen(command, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                    try:
                        start = exchange(child, {'now_us': 1000})
                        self.assertEqual((start['startup'], start['pending']), ('waiting', [1, 1000]))
                        with self.assertRaises(FrameWriterBusy):
                            with FrameLease(('eye',), directory=directory):
                                pass
                        if abort == 'eof':
                            child.stdin.close()
                        else:
                            child.stdin.write('{"now_us":')
                            child.stdin.flush()
                            child.terminate()
                        self.assertEqual(child.wait(timeout=4), 1)
                        failure = json.loads(child.stdout.readline())
                        self.assertEqual((failure['startup'], failure['writes']), ('failed', []))
                        self.assertTrue(failure['transport_closed'])
                        self.assertFalse(path.exists())
                        with FrameLease(('eye',), directory=directory):
                            pass
                    finally:
                        if child.poll() is None:
                            child.kill()

    def test_established_session_across_clock_outage_and_disconnect(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                run_case(self, mode, os.environ.get('SRANIPAL_TEST_LIBRARY'))

    def test_abandoned_shutdown_releases_writer_without_acknowledging(self):
        for ending in ('deadline', 'stdin-closed', 'interrupted'):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                command = [EXE, '--frame-dir', directory, '--association', 'wearable-only',
                           '--channel', '3', '--subscribed-streams', '0x505',
                           '--shutdown-timeout-ms', '2', '--request-timeout-ms', '100']
                with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) as child:
                    try:
                        exchange(child, {'now_us': 1000, 'sample': [1000, 500, 1000],
                                         'usb_hex': wire(gaze(1, 0)[0]).hex()})
                        start = exchange(child, {'stop': True, 'now_us': 1100})
                        self.assertEqual((start['shutdown'], len(start['writes'])), ('waiting', 1))
                        self.assertTrue((directory / 'eye.frame').is_file())
                        if ending == 'deadline':
                            # An otherwise valid final ACK arrives exactly at the overall cutoff.
                            ack = envelope(8, inner(0x52, 1, 1230))
                            final = exchange(child, {'now_us': 3100, 'usb_hex': ack.hex()})
                            self.assertIn('deadline', final['error'])
                        else:
                            if ending == 'stdin-closed':
                                child.stdin.close()
                            else:
                                child.stdin.write('{"usb_hex":"')
                                child.stdin.flush()
                                child.terminate()
                            child.wait(timeout=4)
                            final = json.loads(child.stdout.readline())
                        self.assertEqual(final['shutdown'], 'failed')
                        self.assertEqual(final['writes'], [])
                        self.assertTrue(final['transport_closed'])
                        self.assertFalse(final['channel_closed'])
                        self.assertEqual(child.wait(timeout=4), 1)
                        self.assertFalse((directory / 'eye.frame').exists())
                        with FrameLease(('eye',), directory=directory):
                            pass
                    finally:
                        if child.poll() is None:
                            child.kill()


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['--report']:
        check = unittest.TestCase()
        print(json.dumps(dict(scope='Scripted USB bulk reads and clock exchanges on an established session; Python EyeService, Rust streaming driver, and both C SDK eye getters.',
                              hardware_tested=False,
                              trials=[run_case(check, mode, os.environ['SRANIPAL_TEST_LIBRARY']) for mode in MODES]), indent=2))
    else:
        unittest.main()
