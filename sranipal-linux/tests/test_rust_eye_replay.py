"""Compare standalone eye event replay with the Python pipeline and both C SDK getters."""
import ctypes as C
from io import BytesIO
import json
import os
from pathlib import Path
from sranipal_linux.model_assets import asset_root
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest

import numpy as np

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.frames import (
    EYE_IMAGE_END, EYE_LEGACY_VALUES_END, EYE_VERBOSE_END,
    EyeData, EyeDataV2, Verbose,
)
from sranipal_linux.readout import RecordedEyeInput
from sranipal_linux.timed_eye_capture import write_event, write_header
from sranipal_linux.tobii_link import UsbServiceMessage, wrap_service_message
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import desc, event_wearable, inner, typed, uint

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / 'rust/target/release/sranipal-eye-replay'
ASSETS = asset_root()
FRAME_HEADER = struct.Struct('<8sIIQ')
FRAME_SIZE = C.sizeof(EyeDataV2)
REPORTS = []
LIFECYCLE = {}


def notification(opcode, payload):
    return decode_service_message(inner(0x53, 0, opcode, payload))


def gaze(sequence, offset, *, x_fixed=None):
    payload = bytearray(event_wearable(sequence))
    for field, sign in ((4, 1), (10, -1)):
        # Set the first component of the existing signed 16.16 direction vector.
        key = desc(0x20bb9) + uint(field) + desc(0x31f42) + bytes([3]) + struct.pack('>I', 4)
        fixed = ((sequence % 17) - 8) * 8192 if x_fixed is None else x_fixed
        struct.pack_into('>i', payload, payload.index(key) + len(key), sign * fixed)
    return notification(0x505, bytes(payload)), offset


def image(eye, sequence, phase, *, level=None):
    y, x = np.ogrid[:200, :200]
    backgrounds = ((100, 100), (30, 240), (60, 50))
    if level is None:
        level = backgrounds[(phase-1) % len(backgrounds)][eye]
    pixels = (level + ((x//2 + 3*y//2 + eye) % 5) - 2).astype(np.uint8).tobytes()
    region = (desc(0x20100) + uint(0) + desc(0x932c8) + uint(eye) +
              typed(3, bytes(4))*2 + uint(0)*2 + uint(200)*3 + uint(0))
    fields = [(1, typed(6, struct.pack('>Q', 1230 + eye + phase))),
              (2, uint(8)), (4, uint(sequence)), (8, region),
              (15, typed(0x15, struct.pack('>I', len(pixels)) + pixels))]
    payload = desc((len(fields) << 16) | 0xbb8) + b''.join(desc(0x20bb9) + uint(k) + v for k, v in fields)
    return notification(0x50b, payload), 98000


def events():
    # Signed SDK frame numbers cross zero's two's-complement boundary here.
    start = (1 << 31) - 3
    yield gaze(start, -7500)
    yield image(1, start+1, 1)
    yield gaze(start+1, 55500)
    yield image(0, start+1, 1)
    # Repeated images must still advance both predictors through their warmup.
    for i in range(2, 27):
        yield gaze(start+i, 5500 - i*2000)
    yield image(0, start+26, 2)
    yield image(1, start+26, 2)
    yield gaze(start+27, -21500)
    yield image(1, start+28, 3)
    yield image(0, start+28, 3)
    yield gaze(start+28, 36500)


def capture(records, association, capture_format='timed-eye'):
    result = BytesIO()
    if capture_format == 'timed-eye':
        write_header(result, association)
    for message, offset in records:
        if capture_format == 'timed-eye':
            write_event(result, message, offset)
        elif capture_format == 'service':
            result.write(message.encode())
        elif capture_format == 'usb':
            result.write(wrap_service_message(message.encode(), length_mode='excludes-prefix'))
        else:
            # Interleave a different channel between two fragments of the selected message.
            wire = message.encode()
            for mask, fragment in ((8, wire[:19]), (2, b'unrelated'), (8, wire[19:])):
                result.write(struct.pack('<II', mask, 8 + len(fragment)) + fragment)
    return result.getvalue()


def reference(records, association, raw_offset=None):
    expected = {}
    decoder = RecordedEyeInput(0, False)

    def publish(frame, *, eye_aux=None):
        expected[frame.frame_sequence] = (bytes(frame), bytes(frame.verbose) if eye_aux is None else eye_aux)

    with EyeRuntime(decoder, association=association, publish_eye_image=association != 'wearable-only',
                    publisher=publish) as runtime:
        for message, offset in records:
            decoder.offset = offset if raw_offset is None else raw_offset
            runtime.consume(UsbServiceMessage(0, message))
    return expected


def compare_payload(check, payload, expected_frame, expected_aux):
    frame = EyeDataV2.from_buffer_copy(payload)
    expected = EyeDataV2.from_buffer_copy(expected_frame)
    expected_values = []
    actual_values = []
    for which in ('left', 'right'):
        for obj, values in ((frame, actual_values), (expected, expected_values)):
            single = getattr(obj.verbose, which)
            expression = getattr(obj, which + '_expression')
            values.extend((single.openness, expression.wide, expression.squeeze, expression.frown))
            single.openness = expression.wide = expression.squeeze = expression.frown = 0.
    check.assertEqual(bytes(frame), bytes(expected), 'non-prediction fields differ')
    aux = payload[FRAME_SIZE:]
    check.assertEqual(len(aux), len(expected_aux))
    check.assertEqual(aux[:EYE_VERBOSE_END], expected_aux[:EYE_VERBOSE_END])
    if len(aux) > EYE_VERBOSE_END:
        check.assertEqual(aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END], expected_aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END])
        for section in (slice(EYE_VERBOSE_END, EYE_LEGACY_VALUES_END), slice(EYE_IMAGE_END, None)):
            actual_values.extend(np.frombuffer(aux[section], '<f4'))
            expected_values.extend(np.frombuffer(expected_aux[section], '<f4'))
    np.testing.assert_allclose(actual_values, expected_values, rtol=2e-5, atol=2e-5)
    return float(np.max(np.abs(np.array(actual_values) - np.array(expected_values))))


@enrolled_eye_sdk
def sdk_final(check, sdk, payload, has_images):
    frame = EyeDataV2.from_buffer_copy(payload)
    aux = payload[FRAME_SIZE:]
    image_buffer = (C.c_ubyte * 20000)()
    v2 = EyeDataV2()
    v1 = EyeData()
    sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
    sdk.GetEyeData_v2.argtypes = [C.POINTER(EyeDataV2)]
    sdk.GetEyeData.argtypes = [C.POINTER(EyeData)]
    sdk.SRanipalLinux_GetEyeFrameCapabilities.argtypes = [
        C.POINTER(EyeDataV2), C.c_void_p, C.c_int32, C.POINTER(C.c_int32), C.POINTER(C.c_int32)]
    sdk.GetEyeDataAndImage.argtypes = [C.POINTER(EyeData), C.POINTER(C.c_void_p), C.POINTER(C.c_void_p)]
    for kind in (0, 2):
        check.assertEqual(sdk.Initial(kind, None), 0)
    has_image = C.c_int32()
    has_prediction = C.c_int32()
    check.assertEqual(sdk.GetEyeData_v2(C.byref(v2)), 0)
    check.assertEqual(bytes(v2), bytes(frame))
    check.assertEqual(sdk.SRanipalLinux_GetEyeFrameCapabilities(
        C.byref(v2), image_buffer, len(image_buffer), C.byref(has_image), C.byref(has_prediction)), 0)
    check.assertEqual(bytes(v2), bytes(frame))
    check.assertEqual((has_image.value, has_prediction.value), (int(has_images), int(has_images)))
    measured = Verbose.from_buffer_copy(aux)
    check.assertEqual(sdk.GetEyeData(C.byref(v1)), 0)
    check.assertEqual((v1.frame_sequence, v1.timestamp), (frame.frame_sequence, frame.timestamp))
    legacy = (C.c_float * 6)()
    img_ptr = C.c_void_p(C.addressof(image_buffer))
    val_ptr = C.c_void_p(C.addressof(legacy))
    if has_images:
        predictions = struct.unpack_from('<6f', aux, EYE_VERBOSE_END)
        projected = Verbose.from_buffer_copy(aux)
        projected.left.openness, projected.right.openness = predictions[2:4]
        check.assertEqual(bytes(v1.verbose), bytes(projected))
        check.assertEqual(v1.no_user, int(predictions[0] > 0))
        pixels = aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END]
        check.assertEqual(bytes(image_buffer), pixels)
        C.memset(image_buffer, 0, len(image_buffer))
        check.assertEqual(sdk.GetEyeDataAndImage(C.byref(v1), C.byref(img_ptr), C.byref(val_ptr)), 0)
        check.assertEqual((v1.frame_sequence, v1.timestamp), (frame.frame_sequence, frame.timestamp))
        check.assertEqual(bytes(v1.verbose), bytes(measured))
        check.assertEqual(bytes(image_buffer), pixels)
        check.assertEqual(tuple(legacy), predictions)
    else:
        check.assertEqual(bytes(v1.verbose), bytes(measured))
        check.assertEqual(sdk.GetEyeDataAndImage(C.byref(v1), C.byref(img_ptr), C.byref(val_ptr)), 13)


def exercise(tmp, association, capture_format, library):
    check = unittest.TestCase()
    records = list(events())
    raw = capture_format != 'timed-eye'
    if raw:
        records = [record for record in records if record[0].opcode == 0x505][-4:]
    expected = reference(records, association, raw_offset=33000 if raw else None)
    # Expectations independent of the image assembler and predictor oracle.
    check.assertEqual(len(expected), 4 if raw else {'wearable-only': 29, 'htc-buffer': 29,
                                     'matching-frame-id': 3, 'latest-image': 27}[association])
    final = next(reversed(expected))
    has_images = association != 'wearable-only'
    if association == 'htc-buffer':
        first_aux = next(iter(expected.values()))[1]
        check.assertEqual(first_aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END], bytes(20000))
        # Check the source fixture crosses the prediction warmup threshold.
        opens = [EyeDataV2.from_buffer_copy(f).verbose.left.openness for f, _ in expected.values()]
        check.assertGreater(max(opens)-min(opens), .05)
        check.assertTrue(any(.1 < value < .9 for value in opens))
    directory = tmp / 'frames'
    recording = tmp / 'eye.events'
    recording.write_bytes(capture(records, association, capture_format))
    args = [EXE, '--input', recording, '--frame-dir', directory, '--assets', ASSETS,
            '--event-interval-ms', '20', '--hold-last-ms', '260']
    if raw:
        args.extend(['--format', capture_format, '--clock-offset-us', '33000', '--association', association])
    if capture_format == 'usb':
        args.extend(['--length-mode', 'excludes-prefix'])
    if capture_format == 'platform-usb':
        args.extend(['--channel', '3'])
    os.environ['SRANIPAL_LINUX_FRAME_DIR'] = str(directory)
    sdk = C.CDLL(library)
    matched = {}
    fractional_frames = 0
    final_checked = False
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 12
        while process.poll() is None and time.monotonic() < deadline:
            try:
                data = (directory / 'eye.frame').read_bytes()
            except FileNotFoundError:
                time.sleep(.002)
                continue
            magic, kind, length, _ = FRAME_HEADER.unpack_from(data)
            payload = data[FRAME_HEADER.size:]
            check.assertEqual((magic, kind, length), (b'SRLINUX1', 2, len(payload)))
            received = EyeDataV2.from_buffer_copy(payload)
            sequence = received.frame_sequence
            if sequence not in matched:
                openness = (received.verbose.left.openness, received.verbose.right.openness)
                fractional_frames += any(.01 < value < .99 for value in openness)
                matched[sequence] = compare_payload(check, payload, *expected[sequence])
                if sequence == final:
                    sdk_final(check, sdk, payload, has_images)
                    final_checked = True
            time.sleep(.002)
        output, error = process.communicate(timeout=1)
        check.assertEqual(process.returncode, 0, error + output)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    report = json.loads(output)
    check.assertEqual(report['frames_published'], len(expected))
    check.assertEqual(report['rejected_wearable_samples'], 0)
    check.assertEqual(report['wearable_convergence'], dict(valid=True, value=12.5, source_timestamp=123456789))
    check.assertEqual(report['rejected_image_events'], 0)
    check.assertTrue(report['eof'])
    check.assertIsNone(report['cleanup_error'])
    images = [aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END] for _, aux in expected.values()] if has_images else []
    runs = sum(i == 0 or image != images[i-1] for i, image in enumerate(images))
    check.assertEqual((report['model_runs'], report['cache_hits']), (runs, len(images) - runs))
    check.assertTrue(final_checked, 'final SDK publication was not available')
    for kind, api, cls in ((0, sdk.GetEyeData, EyeData), (2, sdk.GetEyeData_v2, EyeDataV2)):
        check.assertEqual(api(C.byref(cls())), 13)
        check.assertEqual(sdk.Release(kind), 0)
    check.assertFalse((directory / 'eye.frame').exists())
    with FrameLease(('eye',), directory=directory):
        pass
    # A latest-frame reader can legitimately miss an intermediate publication.
    check.assertGreaterEqual(len(matched), max(2, int(.8 * len(expected))))
    return {'association': association, 'format': capture_format, 'reference_frames': len(expected),
            'compared_frames': len(matched), 'max_abs_difference': max(matched.values()),
            'model_evaluations': runs, 'image_cache_hits': len(images) - runs,
            'fractional_eyelid_frames': fractional_frames if has_images else None,
            'sdk_v1_v2_matched': True, 'cleanup_verified': True}


@unittest.skipUnless(EXE.is_file(), 'Build sranipal-eye-replay first')
class RustEyeReplayTests(unittest.TestCase):
    def test_python_and_sdk_differential(self):
        sdk = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not sdk:
            self.skipTest('native SDK test library not selected')
        for association, fmt in [('htc-buffer', 'timed-eye'), ('latest-image', 'timed-eye'),
                                 ('matching-frame-id', 'timed-eye'), ('wearable-only', 'timed-eye'),
                                 ('wearable-only', 'service'), ('wearable-only', 'usb'),
                                 ('wearable-only', 'platform-usb')]:
            with self.subTest(association=association, format=fmt), tempfile.TemporaryDirectory() as tmp:
                env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
                env["SRANIPAL_LINUX_ASSETS"] = str(ASSETS)
                env.update(OPENBLAS_NUM_THREADS='2', SRANIPAL_LINUX_HID_NODE='frame')
                result = subprocess.run([sys.executable, __file__, '--exercise', tmp, association, fmt, sdk],
                                        capture_output=True, text=True, env=env, timeout=18)
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertTrue(report['sdk_v1_v2_matched'])
                REPORTS.append(report)

    def test_invalid_record_drops_publication_and_busy_writer_keeps_its_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'events'
            directory = Path(tmp) / 'frames'
            valid = capture([gaze(42, -18000)], 'wearable-only')
            args = [EXE, '--input', path, '--frame-dir', directory]
            path.write_bytes(valid)
            with FrameLease(('eye',), directory=directory, wearable_only=True) as owner:
                frame = EyeDataV2()
                frame.frame_sequence = 123
                owner(frame)
                initial = (directory / 'eye.frame').read_bytes()
                result = subprocess.run(args, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((directory / 'eye.frame').read_bytes(), initial)
                LIFECYCLE['busy_writer_preserved_other_frame'] = True
            path.write_bytes(valid + struct.pack('<Iq', 60, 0) + b'short')
            result = subprocess.run(args, capture_output=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((directory / 'eye.frame').exists())
            with FrameLease(('eye',), directory=directory):
                pass
            LIFECYCLE['truncated_capture_removed_own_frame_and_released_lease'] = True

    def test_sigterm_releases_output_for_a_second_producer(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'events'
            directory = Path(tmp) / 'frames'
            path.write_bytes(capture([gaze(57, -33000)], 'wearable-only'))
            args = [EXE, '--input', path, '--frame-dir', directory]
            process = subprocess.Popen([*args, '--hold-last-ms', '5000'],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 4
                frame = directory / 'eye.frame'
                while not frame.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(.002)
                self.assertTrue(frame.exists(), 'writer did not publish in time')
                process.send_signal(signal.SIGTERM)
                output, error = process.communicate(timeout=3)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
            self.assertEqual(process.returncode, 0, error)
            report = json.loads(output)
            self.assertTrue(report['interrupted'])
            self.assertEqual(report['last_sequence'], 57)
            self.assertIsNone(report['cleanup_error'])
            self.assertFalse(frame.exists())
            retry = subprocess.run(args, capture_output=True, text=True, timeout=5)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            retried = json.loads(retry.stdout)
            self.assertEqual(retried['frames_published'], 1)
            self.assertEqual(retried['last_sequence'], 57)
            self.assertFalse(frame.exists())
            LIFECYCLE['sigterm_removed_own_frame'] = True
            LIFECYCLE['second_native_producer_published_after_sigterm'] = True


if __name__ == '__main__':
    if sys.argv[1:2] == ['--exercise']:
        print(json.dumps(exercise(Path(sys.argv[2]), *sys.argv[3:])))
    else:
        unittest.main()
