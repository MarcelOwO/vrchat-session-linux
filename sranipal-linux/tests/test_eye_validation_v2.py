"""Exercise v2 capture against synthetic camera/prediction publications."""
from contextlib import ExitStack, redirect_stdout
import ctypes as C
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from sranipal_linux import eye_validation, eye_validation_v2 as v2
from sranipal_linux.sdk_capture import load_records
from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.frames import EyeDataV2, Verbose, publish
from sranipal_linux.runtime_host import RuntimeHost
from test_runtime_global_modules import WireClient


class EyeV2RecordingTests(unittest.TestCase):
    def test_metadata_pixels_order_and_missing_records(self):
        key = lambda n: (n, 21 + n)
        image = lambda n: bytes([n]) * 20000
        camera = lambda n: (key(n), image(n), (1, n % 2))
        pred = lambda n: (key(n), image(n), tuple(float(i+n) for i in range(30)))
        cameras = [None, camera(2), camera(1), camera(2), camera(2), camera(4), camera(5)]
        predictions = [pred(1), pred(2), pred(2), pred(3), None, None,
                       (key(5), image(19), pred(5)[2])]
        step = 0
        def advance(_):
            nonlocal step
            step += 1
        records, report = v2.collect(lambda: cameras[step], lambda: predictions[step], 5, 7,
                                     clock=lambda: step, sleep=advance)
        self.assertEqual([v2.META.unpack_from(r) for r in records],
                         [(*key(n), 1, n % 2, *pred(n)[2]) for n in (1, 2)])
        self.assertEqual([r[v2.META.size:] for r in records], [image(1), image(2)])
        self.assertEqual(report['matching_metadata_with_different_pixels'], 1)

    def test_nonconsecutive_key_reuse_cannot_replace_source_or_accepted_record(self):
        image = bytes([11])*20000
        for side in (0, 1):
            for accepted in (False, True):
                with self.subTest(side=side, accepted=accepted):
                    camera_a = ((7, 81), image, (1, 0))
                    predictor_a = ((7, 81), image, (1.,)*30)
                    start = (camera_a, predictor_a)[side]
                    b = ((8, 82), image, start[2])
                    changed = (start[0], image, (0, 1) if side == 0 else (2.,)*30)
                    source = iter((start, b, changed))
                    other = (predictor_a, camera_a)[side] if accepted else None
                    readers = [lambda: next(source), lambda: other]
                    if side:
                        readers.reverse()
                    with self.assertRaisesRegex(ValueError, 'conflicting'):
                        v2.collect(*readers, 3, 1, clock=lambda: 0, sleep=lambda _: None)

    def test_empty_placeholder_and_conflict(self):
        zero = bytes(20000)
        camera = ((0, 0), zero, (0, 0))
        pred = ((0, 0), zero, (0.,)*30)
        timer = iter([0, 0, 1])
        records, report = v2.collect(lambda: camera, lambda: pred, 1, 1,
                                     clock=lambda: next(timer), sleep=lambda _: None)
        self.assertFalse(records)
        self.assertEqual(report['empty_startup_pairs'], 1)
        cameras = iter([camera, ((0, 0), zero, (1, 1))])
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            v2.collect(lambda: next(cameras), lambda: None, 1, 1, clock=lambda: 0, sleep=lambda _: None)

    @unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'native SDK library required')
    def test_public_sdk_lifecycle_module_reads_and_30_slot_replay(self):
        with ExitStack() as resources:
            root = Path(resources.enter_context(tempfile.TemporaryDirectory()))
            frames = root/'frames'
            resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(frames)))
            source = root/'SRanipal.dll'
            shutil.copyfile(os.environ['SRANIPAL_TEST_LIBRARY'], source)
            lib = C.CDLL(str(source))
            client_path = root/'ViveSR_Client.dll'
            client_path.write_bytes(b'local wire adapter')
            runtime = SimpleNamespace(association='htc-buffer', publish_eye_image=True,
                                      set_prediction_bypass=lambda kind, enabled: None,
                                      state=SimpleNamespace(value='running'))
            host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=runtime))
            master, alive = host.start(0, 0)
            resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master),
                                               SRANIPAL_LINUX_ALIVE_PORT=str(alive)))
            resources.callback(host.close)
            wire = WireClient(master, os.getpid())
            resources.callback(wire.close)
            self.assertEqual(wire.register(), 0)
            calls = []
            def create(kind, handle):
                status, value = wire.create(kind)
                C.cast(handle, C.POINTER(C.c_int32))[0] = value
                calls.append(kind)
                return status

            def fields(op, handle, array, count):
                status, reply = wire.request(op, handle, count, payload=bytes(array))
                if status:
                    return status
                pos = 24 * count
                for i, field in enumerate(array):
                    length, = struct.unpack_from('<Q', reply, 24*i+8)
                    if op == 18:
                        field.length = length
                    else:
                        self.assertEqual(field.length, length)
                        C.memmove(field.buffer, reply[pos:pos+length], length)
                        pos += length
                return 0
            adapter = SimpleNamespace(ViveSR_CreateModule=create,
                ViveSR_GetMultiDataSize=lambda *args: fields(18, *args),
                ViveSR_GetMultiData=lambda *args: fields(17, *args))
            def load(path):
                return adapter if Path(path) == client_path else lib
            image = np.arange(20000, dtype='u1').reshape(100, 200)
            frame = EyeDataV2()
            frame.frame_sequence, frame.timestamp = -1, 17
            frame.verbose.left.validity = 1
            values = list(EyeTracker().process_image(image, frame_sequence=-1, timestamp_ms=17,
                               left_origin_valid=True, right_origin_valid=False).processed)
            values[29] += .125
            # Use the same published auxiliary layout as a normal producer.
            publish(frame, eye_aux=bytes(frame.verbose) + bytes(24) + image.tobytes() + struct.pack('<30f', *values))
            archive = root/'captured.bin'
            with patch.object(C, 'CDLL', side_effect=load), patch.object(v2, 'capture', v2._capture_here), \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(eye_validation.main(['--sdk-library', str(source), '--version', '2',
                                 '--frames', '1', '--seconds', '1', '--record-only', str(archive)]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result['client_library_sha256'], hashlib.sha256(client_path.read_bytes()).hexdigest())
            self.assertEqual(calls, [11, 14])
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(eye_validation.main(['--replay', str(archive)]), 0)
            replay = json.loads(output.getvalue())
            self.assertEqual(replay['slots_compared'], 30)
            self.assertEqual(replay['origin_valid_frames'], {'left': 1, 'right': 0})
            self.assertEqual(replay['max_absolute_error'], [0.]*29+[.125])
            self.assertEqual(replay['zero_previews'], 0)


@unittest.skipUnless(os.name == 'posix' and shutil.which('cc'), 'Linux x64 fixture compiler required')
class EyeV2IsolatedSdkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.sdk = cls.root/'SRanipal.dll'
        source = Path(__file__).parent/'native'/'eye_validation_v2_sdk.c'
        subprocess.run(['cc', '-shared', '-fPIC', str(source), '-o', str(cls.sdk)], check=True)
        shutil.copyfile(cls.sdk, cls.root/'ViveSR_Client.dll')

    def test_stdlib_capture_worker_and_torn_field_rejection(self):
        width = v2.META.size + v2.IMAGE_SIZE
        with tempfile.TemporaryDirectory() as temp:
            for torn in (False, True):
                archive = Path(temp)/f'eye-{torn}.bin'
                env = dict(os.environ, PYTHONPATH=str(Path(v2.__file__).resolve().parents[1]))
                if torn:
                    env['EYE_VALIDATION_FIXTURE_TORN'] = '1'
                run = subprocess.run([sys.executable, '-S', '-m', 'sranipal_linux.eye_validation', '--version', '2',
                                      '--sdk-library', self.sdk, '--frames', '1', '--seconds', '.05',
                                      '--record-only', archive], env=env, cwd=temp,
                                     capture_output=True, text=True, timeout=8)
                self.assertEqual(run.returncode, 2 if torn else 0, run.stderr)
                report = json.loads(run.stdout)
                records, version, requested, _ = load_records(archive, b'SREYE001', {2: width}, lambda _, r: r)
                self.assertEqual((version, requested, len(records)), (2, 1, int(not torn)))
                self.assertEqual(report['camera_bracket_changes'] > 0, torn)
                self.assertEqual(report['prediction_bracket_changes'] > 0, torn)
                if records:
                    seq, stamp, left, right, *values = v2.META.unpack_from(records[0])
                    self.assertEqual((seq, stamp, left, right), (1, 123, 1, 0))
                    self.assertEqual(len(values), 30)
                    self.assertAlmostEqual(values[29], 29/30)
                    self.assertEqual(records[0][v2.META.size:], bytes([0x63])*20000)

    def test_stuck_dll_call_has_enforced_process_deadline(self):
        with patch.dict(os.environ, EYE_VALIDATION_FIXTURE_BLOCK='1'), \
                patch.object(v2, '_STARTUP_TEARDOWN_SECONDS', .4):
            with self.assertRaises(TimeoutError):
                v2.capture(self.sdk, 1, .05)
