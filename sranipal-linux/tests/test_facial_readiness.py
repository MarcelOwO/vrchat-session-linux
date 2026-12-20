"""Public lip SDK startup between Python camera open and the first sensor image."""
from contextlib import ExitStack
import ctypes
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.facial_readiness import MAGIC, RECORD_NAMES, announce_facial_camera, announced_facial_camera
from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.frames import LipDataV1, LipDataV2
from sranipal_linux.lip_capture import FacialCaptureError, FacialFrameWaitTimeout
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux.lip_runtime import FacialCameraOpenError, FacialRuntime
from test_lip_capture import Backend

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'tools'), *sys.path]):
    from standalone_host_process import DEFAULT_HOST, standalone_host


def ready(directory):
    return [announced_facial_camera(directory, kind) for kind in (9, 10, 15)]


def camera():
    return FacialCameraCandidate('/dev/video4', '0bb4:0321', 'HTC Multimedia Camera', 0, '/sys/mock')


class FacialReadiness(unittest.TestCase):
    def test_only_a_locked_private_record_for_the_selected_versions_is_recognized(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            for version, expected in ((1, [True, True, False]), (2, [True, False, True]),
                                      ('both', [True, True, True])):
                with self.subTest(version=version):
                    with announce_facial_camera(directory, version):
                        self.assertEqual(ready(directory), expected)
                        self.assertFalse(announced_facial_camera(directory, 11))
                    self.assertEqual(ready(directory), [False]*3)

            record = directory / RECORD_NAMES['both']
            with record.open('r+b') as file:
                fcntl.flock(file, fcntl.LOCK_EX)
                for data in (b'', MAGIC[:-1], b'BADMAGIC', MAGIC + b'X'):
                    file.seek(0)
                    file.write(data)
                    file.truncate()
                    file.flush()
                    self.assertEqual(ready(directory), [False]*3)
                file.seek(0)
                file.write(MAGIC)
                file.truncate()
                file.flush()
                record.chmod(0o622)
                self.assertEqual(ready(directory), [False]*3)
                record.chmod(0o600)
                os.link(record, directory/'extra')
                self.assertEqual(ready(directory), [False]*3)
                (directory/'extra').unlink()
                record.rename(directory/'backing')
                record.symlink_to('backing')
                self.assertEqual(ready(directory), [False]*3)
                record.unlink()
                os.mkfifo(record, 0o600)
                self.assertEqual(ready(directory), [False]*3)

    def test_failed_open_timeouts_errors_and_reopen_use_separate_readiness_lifetimes(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            rejected = Backend()
            rejected.camera.set = lambda *_: False
            with self.assertRaises(FacialCameraOpenError):
                FacialRuntime.open(camera(), swap_halves=False, backend=rejected)
            self.assertEqual(ready(directory), [False]*3)

            with FrameLease(('lip-v1','lip')) as supervisor:
                for _ in range(2):
                    with FacialRuntime.open(camera(), swap_halves=False, backend=Backend(), version='both',
                                            publisher=supervisor) as runtime:
                        self.assertEqual(ready(directory), [True]*3)
                        with patch.object(runtime.capture, 'read', side_effect=FacialFrameWaitTimeout):
                            with self.assertRaises(FacialFrameWaitTimeout):
                                runtime.step_host_monotonic()
                        self.assertEqual(ready(directory), [True]*3)
                        with patch.object(runtime.capture, 'read', side_effect=FacialCaptureError('unplugged')):
                            with self.assertRaises(FacialCaptureError):
                                runtime.step_host_monotonic()
                        self.assertEqual(ready(directory), [False]*3)
                with FacialRuntime.open(camera(), swap_halves=False, backend=Backend(), version='both',
                                        publisher=supervisor):
                    self.assertEqual(ready(directory), [True]*3)
                self.assertEqual(ready(directory), [False]*3)
            with self.assertRaises(ValueError):
                FacialRuntime.open(camera(), swap_halves=False, backend=Backend(), publisher=supervisor)

    def test_process_exit_retires_cold_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            child = subprocess.Popen([sys.executable, '-c', '''
import sys
from sranipal_linux.facial_readiness import announce_facial_camera
record = announce_facial_camera(sys.argv[1], 'both')
print('ready', flush=True)
sys.stdin.read()
''', directory], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), 'ready')
                self.assertEqual(ready(directory), [True]*3)
            finally:
                child.kill()
                child.communicate(timeout=5)
            self.assertEqual(ready(directory), [False]*3)

    @unittest.skipUnless(DEFAULT_HOST.is_file() and (ROOT/'build/native/libSRanipal.so').is_file(),
                         'Build the standalone Rust host and Linux SDK')
    def test_rust_host_reads_python_camera_readiness_then_both_real_sdk_frames(self):
        sdk = ctypes.CDLL(str(ROOT/'build/native/libSRanipal.so'))
        sdk.Initial.argtypes = [ctypes.c_int, ctypes.c_void_p]
        for version in (1, 2, 'both'):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                frames, consumer = root/'frames', root/'consumer'
                consumer.mkdir(mode=0o700)
                _, ports = stack.enter_context(standalone_host(frames))
                stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(ports[0]),
                                               SRANIPAL_LINUX_FRAME_DIR=str(consumer)))
                with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(frames)):
                    runtime = stack.enter_context(FacialRuntime.open(camera(), swap_halves=False,
                        version=version, backend=Backend(), publish_preview=True))
                sdk.SRanipalLinux_DestroyRuntimeConnection()
                stack.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)
                selected = (1, 3) if version == 'both' else (1,) if version == 1 else (3,)
                for kind in set((1, 3)) - set(selected):
                    self.assertNotEqual(sdk.Initial(kind, None), 0)
                outputs = []
                for kind in selected:
                    self.assertEqual(sdk.Initial(kind, None), 0)
                    stack.callback(sdk.Release, kind)
                    record, getter = (LipDataV1(), sdk.GetLipData) if kind == 1 else (LipDataV2(), sdk.GetLipData_v2)
                    preview = (ctypes.c_ubyte * 320000)()
                    preview[0] = 123
                    record.frame = -1
                    record.image = ctypes.addressof(preview)
                    self.assertEqual(getter(ctypes.byref(record)), 13)
                    self.assertEqual((record.frame, preview[0]), (-1, 123))
                    outputs.append((record, getter, preview))
                for generation, pixel in enumerate((0, 105)):
                    if generation:
                        runtime.close()
                        self.assertEqual(ready(frames), [False]*3)
                        for record, getter, _ in outputs:
                            self.assertEqual(getter(ctypes.byref(record)), 13)
                        backend = Backend()
                        backend.camera.frame.fill(pixel)
                        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(frames)):
                            runtime = stack.enter_context(FacialRuntime.open(camera(), swap_halves=False,
                                version=version, backend=backend, tracker=runtime.tracker, publish_preview=True))
                        self.assertTrue(announced_facial_camera(frames, 9))
                        for record, getter, _ in outputs:
                            self.assertEqual(getter(ctypes.byref(record)), 13)
                    expected = runtime.step_host_monotonic()
                    self.assertEqual(ready(frames), [False]*3)
                    for (record, getter, preview), wire in zip(outputs, expected if version == 'both' else (expected,)):
                        self.assertEqual(getter(ctypes.byref(record)), 0)
                        self.assertEqual((record.frame, record.time), (1, wire.time))
                        self.assertEqual(list(record.weights), list(wire.weights))
                        self.assertEqual(bytes(preview), bytes([pixel])*320000)
                self.assertEqual(list(consumer.glob('*.frame')), [])


if __name__ == '__main__':
    unittest.main()
