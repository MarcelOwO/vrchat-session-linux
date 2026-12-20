"""Read the public eye/lip previews from a host with a separate frame directory."""
from contextlib import contextmanager
import ctypes as C
import multiprocessing
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.frames import EyeDataV2, LipDataV2, LipWire, publish
from sranipal_linux.runtime_host import RuntimeHost
from test_standalone_sdk_clients import DEFAULT_HOST, standalone_host


def python_file_host(directory, pipe):
    os.environ['SRANIPAL_LINUX_FRAME_DIR'] = str(directory)
    service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
    host = RuntimeHost(service, module_types=(9, 15, 11, 14))
    try:
        pipe.send(host.start(0, 0))
        pipe.recv()
    finally:
        host.close()
        pipe.close()


@contextmanager
def python_host(directory):
    context = multiprocessing.get_context('spawn')
    with _python_ports(context, directory) as ports:
        yield ports


@contextmanager
def _python_ports(context, directory):
    parent, child = context.Pipe()
    host = context.Process(target=python_file_host, args=(directory, child))
    host.start()
    child.close()
    try:
        if not parent.poll(5):
            raise TimeoutError('Python fixture host did not announce its ports')
        yield parent.recv()
    finally:
        try:
            if host.is_alive():
                parent.send('stop')
        finally:
            parent.close()
            host.join(5)
            if host.is_alive():
                host.kill()
                host.join()
        if host.exitcode:
            raise RuntimeError(f'Python fixture host exited with status {host.exitcode}')


@unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'Build the native SDK')
class HostedPreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.producer = Path(tmp.name) / 'producer'
        self.client = Path(tmp.name) / 'client'
        self.client.mkdir(mode=0o700)
        self.sdk = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        self.sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
        self.sdk.GetLipData_v2.argtypes = [C.POINTER(LipDataV2)]
        metadata = C.POINTER(C.c_int32)
        self.sdk.SRanipalLinux_GetEyeFrameWithPreview.argtypes = [
            C.POINTER(EyeDataV2), C.c_void_p, C.c_int32, metadata]
        for getter in (self.sdk.SRanipalLinux_GetEyePreview, self.sdk.SRanipalLinux_GetLipPreview):
            getter.argtypes = [C.c_void_p, C.c_int32, metadata, metadata]

    def publish(self, kind, directory, seq, stamp, pixels):
        if kind == 2:
            eye = EyeDataV2(frame_sequence=seq, timestamp=stamp)
            aux = bytes(eye.verbose)
            if pixels is not None:
                aux += bytes(24) + pixels
            publish(eye, directory, eye_aux=aux)
        else:
            publish(LipWire(frame=seq, time=stamp), directory, preview=pixels)

    def compare_preview(self, kind):
        eye = kind == 2
        read = self.sdk.SRanipalLinux_GetEyePreview if eye else self.sdk.SRanipalLinux_GetLipPreview
        size = 20000 if eye else 320000
        first = (bytes(range(256)) * (size // 256 + 1))[:size]
        recovered = first[::-1]
        fill = b'\xa5' * size

        def verify(status, sequence=-1, timestamp=-2, image=fill, wearable=False):
            # Compare the separate getter with the existing atomic eye getter
            # or original-compatible GetLipData_v2, including both image guards.
            for simple in (False, True):
                with self.subTest(kind=kind, simple=simple, expected=status, sequence=sequence):
                    buf = (C.c_ubyte * (size + 2))()
                    C.memset(buf, 0xa5, len(buf))
                    pixels = C.addressof(buf) + 1
                    if simple:
                        seq, stamp = C.c_int32(-1), C.c_int32(-2)
                        actual = read(pixels, size, C.byref(seq), C.byref(stamp))
                        metadata = seq.value, stamp.value
                    elif eye:
                        record = EyeDataV2(frame_sequence=-1, timestamp=-2)
                        present = C.c_int32(-1)
                        actual = self.sdk.SRanipalLinux_GetEyeFrameWithPreview(
                            C.byref(record), pixels, size, C.byref(present))
                        if wearable:
                            self.assertEqual((actual, present.value, record.frame_sequence, record.timestamp),
                                             (0, 0, 42, 900))
                            self.assertTrue(bytes(buf) == b'\xa5' + fill + b'\xa5')
                            continue
                        metadata = record.frame_sequence, record.timestamp
                        self.assertEqual(present.value, 1 if status == 0 else -1)
                    else:
                        record = LipDataV2(frame=-1, time=-2, image=pixels)
                        actual = self.sdk.GetLipData_v2(C.byref(record))
                        metadata = record.frame, record.time
                        self.assertEqual(record.image, pixels)
                    self.assertEqual((actual, *metadata), (status, sequence, timestamp))
                    self.assertTrue(bytes(buf) == b'\xa5' + image + b'\xa5',
                                    'Preview or a guard byte differs from the expected camera output')

        name = 'eye.frame' if eye else 'lip.frame'
        self.publish(kind, self.producer, 41, 888, first)
        self.assertEqual(self.sdk.Initial(kind, None), 0)
        try:
            verify(0, 41, 888, first)
            self.assertFalse((self.client / name).exists())
            self.publish(kind, self.client, 900, 901, b'x' * size)
            self.publish(kind, self.producer, 42, 900, None)
            verify(13, wearable=eye)
            (self.producer / name).unlink()
            verify(13)
            self.publish(kind, self.producer, 1, 17, recovered)
            verify(0, 1, 17, recovered)
        finally:
            self.sdk.Release(kind)

    @enrolled_eye_sdk
    def compare_both(self, port):
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port),
                        SRANIPAL_LINUX_FRAME_DIR=str(self.client), SRANIPAL_LINUX_HID_NODE='frame'):
            self.sdk.SRanipalLinux_DestroyRuntimeConnection()
            try:
                for kind in (2, 3):
                    self.compare_preview(kind)
            finally:
                self.sdk.SRanipalLinux_DestroyRuntimeConnection()

    def test_registered_python_host(self):
        with python_host(self.producer) as ports:
            self.compare_both(ports[0])

    @unittest.skipUnless(DEFAULT_HOST.is_file(), 'Build the standalone Rust host')
    def test_registered_rust_host(self):
        with standalone_host(self.producer) as (_, ports):
            self.compare_both(ports[0])
