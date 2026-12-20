"""Linux extension getters over a negotiated host or legacy local publications."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import ctypes as C
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.frames import EyeDataV2, LipDataV2, LipWire, Verbose, publish
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_server import ContextRequests


def image_pattern(size):
    return (bytes(range(256)) * (size // 256 + 1))[:size]


@unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'Requires the compiled Linux SDK')
class HostedSnapshots(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.client_dir = self.resources.enter_context(tempfile.TemporaryDirectory())
        self.lib = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        self.lib.Initial.argtypes = [C.c_int32, C.c_void_p]
        self.lib.Release.argtypes = [C.c_int32]
        self.eye_read = self.lib.SRanipalLinux_GetEyeFrameCapabilities
        self.eye_read.argtypes = [C.POINTER(EyeDataV2), C.c_void_p, C.c_int32,
                                  C.POINTER(C.c_int32), C.POINTER(C.c_int32)]
        self.lip_read = self.lib.SRanipalLinux_GetLipFrameWithPreview
        self.lip_read.argtypes = [C.POINTER(LipDataV2), C.c_void_p, C.c_int32, C.POINTER(C.c_int32)]
        self.lib.SRanipalLinux_DestroyRuntimeConnection()
        self.ack = b'SRSNAP01'
        self.requests = []
        self.response = {}
        normal = self.original_handle = ContextRequests.handle
        self.probes = 0

        def respond(context, packet):
            _, seq, cmd, camera, predictor, kind = struct.unpack_from('<IHHHHH', packet)
            if cmd == 0x4c53:
                self.assertEqual(len(packet), 14)
                if kind == 0x4c45:
                    self.assertEqual((camera, predictor), (0, 0))
                    self.probes += 1
                    return struct.pack('<Hi', seq, 1)
                self.requests.append((kind, camera, predictor))
                status, body = self.response[kind]
                return struct.pack('<Hi', seq, status) + body
            if cmd == 1:
                self.assertEqual((camera, predictor, kind, packet[14:]), (0, 0, 0x4c46, b'0.1.0-linux;SRSNAP1'))
                # Simulate each host generation independently of RuntimeHost's own offer.
                return normal(context, packet[:12] + bytes(2) + packet[14:]) + self.ack
            return normal(context, packet)

        self.resources.enter_context(patch.object(ContextRequests, 'handle', respond))
        self.host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')),
                                module_types=(9,10,15,11,12,14))
        master, _ = self.host.start(0, 0)
        self.resources.callback(self.host.close)
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=self.client_dir,
            SRANIPAL_LINUX_MASTER_PORT=str(master), SRANIPAL_LINUX_HID_NODE='frame',
            SRANIPAL_LINUX_EYE_ENABLED='1'))
        self.resources.callback(self.lib.SRanipalLinux_DestroyRuntimeConnection)

    def start(self, kind):
        self.assertEqual(self.lib.Initial(kind, None), 0)
        self.resources.callback(self.lib.Release, kind)

    def read_eye(self):
        eye = EyeDataV2()
        C.memset(C.byref(eye), 0xa5, C.sizeof(eye))
        pixels = (C.c_ubyte * 20000)()
        C.memset(pixels, 0xa5, len(pixels))
        has_image, has_expression = C.c_int32(-7), C.c_int32(-8)
        status = self.eye_read(C.byref(eye), pixels, len(pixels), C.byref(has_image), C.byref(has_expression))
        return status, bytes(eye), bytes(pixels), has_image.value, has_expression.value

    def read_lip(self):
        lip = LipDataV2()
        C.memset(C.byref(lip), 0xa5, C.sizeof(lip))
        lip.image = 123
        pixels = (C.c_ubyte * 320000)()
        C.memset(pixels, 0xa5, len(pixels))
        has_image = C.c_int32(-9)
        status = self.lip_read(C.byref(lip), pixels, len(pixels), C.byref(has_image))
        self.assertEqual(lip.image, 123)
        return status, lip, bytes(pixels), has_image.value

    def test_eye_layouts_and_lip_preview_preserve_bytes_with_no_client_files(self):
        self.start(2)
        self.start(3)
        eye = EyeDataV2(frame_sequence=-8, timestamp=43)
        eye.verbose.right.openness = .625
        eye.left_expression.frown = .375
        pixels = image_pattern(20000)
        auxiliary = bytes(eye.verbose) + struct.pack('<6f', *range(6)) + pixels
        for extra, present, expr in ((b'',0,1), (bytes(eye.verbose),0,0),
                (auxiliary,1,1), (auxiliary + bytes(120),1,1)):
            with self.subTest(extra=len(extra)):
                self.response[2] = (0, bytes(eye) + extra)
                self.assertEqual(self.read_eye(), (0, bytes(eye), pixels if present else b'\xa5'*20000, present, expr))
        lip = LipWire(frame=-7, time=65)
        for i in range(60):
            lip.weights[i] = i / 64
        for preview in (b'', image_pattern(320000)):
            self.response[3] = (0, bytes(lip) + preview)
            status, out, img, present = self.read_lip()
            self.assertEqual((status, out.frame, out.time, bytes(out.weights)), (0, -7, 65, bytes(lip.weights)))
            self.assertEqual((img, present), (preview or b'\xa5'*320000, int(bool(preview))))
        self.assertEqual([k for k, _, _ in self.requests], [2]*4 + [3]*2)
        for _, camera, predictor in self.requests:
            self.assertNotEqual(camera, predictor)
            self.assertNotIn(0xffff, (camera, predictor))
        self.assertEqual(list(Path(self.client_dir).glob('*.frame')), [])
        self.assertEqual(self.lib.IsViveProEye(), 1)

    def test_lip_only_negotiation_keeps_eye_layout_local_and_facial_errors_authoritative(self):
        self.ack = b'SRLIP001'
        self.start(2)
        self.start(3)
        publish(EyeDataV2(frame_sequence=41), eye_aux=bytes(20224))
        self.assertEqual(EyeDataV2.from_buffer_copy(self.read_eye()[1]).frame_sequence, 41)
        remote = LipWire(frame=77, time=78)
        remote.weights[3] = .625
        publish(LipWire(frame=99), preview=b'X'*320000)
        self.response[3] = 0, bytes(remote)
        status, out, pixels, present = self.read_lip()
        self.assertEqual((status, out.frame, out.weights[3], present, pixels), (0, 77, .625, 0, b'\xa5'*320000))
        self.response[3] = 13, b''
        status, _, pixels, present = self.read_lip()
        self.assertEqual((status, present, pixels), (13, -9, b'\xa5'*320000))
        self.assertEqual([kind for kind, _, _ in self.requests], [3, 3])
        self.assertEqual(self.probes, 1)

    def test_facial_only_host_can_activate_missing_local_producer_in_combined_profile(self):
        self.ack = b'SRLIP001'
        self.missing_facial_producer(self.lib)

    def test_combined_snapshot_host_can_activate_missing_local_facial_producer_after_eye_init(self):
        with patch.object(ContextRequests, 'handle', self.original_handle):
            self.missing_facial_producer(self.lib, activate_eye=True)

    def test_frozen_017_combined_facial_activation_with_new_host(self):
        original = Path(__file__).resolve().parents[1] / 'build/vrcft-linux-0.1.7/libSRanipal.so'
        if not original.is_file():
            self.skipTest('Retain the frozen 0.1.7 module package to check its activation path')
        old = C.CDLL(str(original))
        old.Initial.argtypes = [C.c_int32, C.c_void_p]
        old.Release.argtypes = [C.c_int32]
        with patch.object(ContextRequests, 'handle', self.original_handle):
            self.missing_facial_producer(old, activate_eye=True)

    def missing_facial_producer(self, sdk, *, activate_eye=False):
        service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
        eye = RuntimeHost(service, external_face=True, announce=True)
        face = RuntimeHost(service, module_types=(9, 10, 15), announce=True)
        with patch.dict(os.environ, SRANIPAL_LINUX_AUTOSTART='both', PATH=self.client_dir):
            os.environ.pop('SRANIPAL_LINUX_MASTER_PORT')
            directory = Path(self.client_dir)
            called = directory / 'requested-service'
            systemctl = directory / 'systemctl'
            systemctl.write_text('#!/bin/sh\necho "$5" > "$SRANIPAL_LINUX_FRAME_DIR/requested-service"\n')
            systemctl.chmod(0o700)
            try:
                eye.start(0, 0)
                if activate_eye:
                    self.assertEqual(sdk.Initial(2, None), 0)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    init = pool.submit(sdk.Initial, 3, None)
                    deadline = time.monotonic() + 2
                    while not called.is_file() and time.monotonic() < deadline:
                        time.sleep(.005)
                    self.assertEqual(called.read_text().strip(), 'sranipal-linux-lip.service')
                    face.start(0, 0)
                    publish(LipWire(frame=35))
                    self.assertEqual(init.result(timeout=3), 0)
                self.assertEqual((eye.context_count, face.context_count), (1, 0))
            finally:
                sdk.Release(3)
                if activate_eye:
                    sdk.Release(2)
                sdk.SRanipalLinux_DestroyRuntimeConnection()
                face.close()
                eye.close()

    def test_existing_standalone_host_acknowledges_full_snapshot_with_facial_subset_offer(self):
        from enrolled_sdk import ENROLLED_CONFIG
        from test_standalone_sdk_clients import DEFAULT_HOST, publish_pair, standalone_host

        if not DEFAULT_HOST.is_file():
            self.skipTest('Build the standalone Rust host')
        with tempfile.TemporaryDirectory() as root:
            frames = Path(root) / 'producer'
            with standalone_host(frames) as (_, ports), patch.dict(os.environ,
                    SRANIPAL_LINUX_MASTER_PORT=str(ports[0]), SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG)):
                publish_pair(frames, 11, .25)
                try:
                    self.assertEqual(self.lib.Initial(2, None), 0)
                    self.assertEqual(self.lib.Initial(3, None), 0)
                    publish_pair(frames, 49, .75)
                    status, raw, _, has_image, has_expression = self.read_eye()
                    self.assertEqual((status, EyeDataV2.from_buffer_copy(raw).frame_sequence, has_image, has_expression),
                                     (0, 49, 1, 1))
                    status, out, _, present = self.read_lip()
                    self.assertEqual((status, out.frame, out.weights[0], present), (0, 49, .75, 1))
                    self.assertEqual(list(Path(self.client_dir).glob('*.frame')), [])
                finally:
                    self.lib.Release(2)
                    self.lib.Release(3)
                    self.lib.SRanipalLinux_DestroyRuntimeConnection()

    def test_missing_standalone_facial_device_does_not_activate_a_second_producer(self):
        from enrolled_sdk import ENROLLED_CONFIG
        from test_standalone_sdk_clients import DEFAULT_HOST, standalone_host

        if not DEFAULT_HOST.is_file():
            self.skipTest('Build the standalone Rust host')
        with tempfile.TemporaryDirectory() as root:
            frames, client = Path(root) / 'producer', Path(self.client_dir)
            with standalone_host(frames), patch.dict(os.environ, SRANIPAL_LINUX_AUTOSTART='both',
                    SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG), PATH=self.client_dir):
                os.environ.pop('SRANIPAL_LINUX_MASTER_PORT')
                publish(EyeDataV2(frame_sequence=1), directory=frames, eye_aux=bytes(20224))
                os.link(frames / 'eye.ports', client / 'eye.ports')
                systemctl = client / 'systemctl'
                systemctl.write_text('#!/bin/sh\necho called > "$SRANIPAL_LINUX_FRAME_DIR/activated"\nexit 1\n')
                systemctl.chmod(0o700)
                try:
                    self.assertEqual(self.lib.Initial(3, None), 1023)
                    self.assertFalse((client / 'activated').exists())
                finally:
                    self.lib.SRanipalLinux_DestroyRuntimeConnection()

    def test_explicit_errors_malformed_data_and_withdrawn_session_never_replace_outputs(self):
        self.start(2)
        self.start(3)
        # These valid local alternatives must never mask a remote failure.
        publish(EyeDataV2(), eye_aux=bytes(20224))
        publish(LipWire(), preview=bytes(320000))
        bad_eye = EyeDataV2()
        bad_eye.verbose.right.openness = float('nan')
        for self.response[2], status in (((1011,b''),1011), ((0,b'bad'),13),
                ((0,bytes(bad_eye)),13), ((0,bytes(EyeDataV2()) + b'\xff'*200),13)):
            self.assertEqual(self.read_eye(), (status, b'\xa5'*240, b'\xa5'*20000, -7, -8))
        bad_lip = LipWire()
        bad_lip.weights[17] = float('inf')
        for self.response[3], status in (((13,b''),13), ((0,bytes(LipWire())+b'x'),13),
                ((0,bytes(bad_lip) + bytes(320000)),13)):
            rc, out, pixels, present = self.read_lip()
            sentinel = LipDataV2()
            C.memset(C.byref(sentinel),0xa5,C.sizeof(sentinel))
            sentinel.image = 123
            self.assertEqual((rc, bytes(out), pixels, present), (status, bytes(sentinel), b'\xa5'*320000, -9))
        self.lib.SRanipalLinux_DestroyRuntimeConnection()
        self.assertEqual(self.read_eye(), (-2, b'\xa5'*240, b'\xa5'*20000, -7, -8))

    def test_camera_only_snapshot_updates_only_measurement_fields_and_no_base_only_fallback(self):
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_HID_NODE='invalid-node'))
        self.start(2)
        eye = EyeDataV2(frame_sequence=19,timestamp=43)
        actual = Verbose()
        actual.left.openness = .5
        self.response[2] = (0, bytes(eye))
        self.assertEqual(self.read_eye(), (13, b'\xa5'*240, b'\xa5'*20000, -7, -8))
        self.response[2] = (0, bytes(eye) + bytes(actual) + bytes(24) + b'X'*20000)
        expected = EyeDataV2.from_buffer_copy(b'\xa5'*240)
        expected.frame_sequence, expected.timestamp, expected.verbose = 19, 43, actual
        self.assertEqual(self.read_eye(), (0, bytes(expected), b'X'*20000, 1, 0))
        self.assertEqual(self.requests[-1][2], 0xffff)

    def test_reconnecting_to_legacy_host_restores_local_getters(self):
        self.start(2)
        self.response[2] = 13, b''
        self.assertEqual(self.read_eye()[0], 13)
        self.assertEqual(self.lib.Release(2), 0)
        self.lib.SRanipalLinux_DestroyRuntimeConnection()
        self.ack = b''
        self.start(2)
        eye = EyeDataV2(frame_sequence=21, timestamp=24)
        publish(eye, eye_aux=bytes(20224))
        self.assertEqual(self.read_eye(), (0, bytes(eye), bytes(20000), 1, 1))
        self.assertEqual(len(self.requests), 1)

    def test_file_only_facial_reads_continue_after_eye_registration_ack(self):
        paused, resume = threading.Event(), threading.Event()
        dispatch = ContextRequests.handle

        def eye_create(context, packet):
            if struct.unpack_from('<HH', packet, 6) == (10, 11):
                paused.set()
                if not resume.wait(2):
                    raise AssertionError('Eye acquisition was not resumed')
            return dispatch(context, packet)

        with patch.dict(os.environ), patch.object(ContextRequests, 'handle', eye_create):
            port = os.environ.pop('SRANIPAL_LINUX_MASTER_PORT')
            publish(LipWire(frame=41))
            self.start(3)
            os.environ['SRANIPAL_LINUX_MASTER_PORT'] = port
            with ThreadPoolExecutor(max_workers=2) as pool:
                eye = pool.submit(self.lib.Initial, 2, None)
                try:
                    self.assertTrue(paused.wait(2))
                    publish(LipWire(frame=42))
                    status, out, _, present = pool.submit(self.read_lip).result(timeout=.5)
                    self.assertEqual((status, out.frame, present), (0, 42, 0))
                    self.assertFalse(eye.done())
                finally:
                    resume.set()
                self.assertEqual(eye.result(timeout=2), 0)
                self.resources.callback(self.lib.Release, 2)

    def test_local_facial_frame_continues_during_unanswered_eye_handshake(self):
        lip = LipWire(frame=71, time=17)
        with patch.dict(os.environ):
            os.environ.pop('SRANIPAL_LINUX_MASTER_PORT')
            publish(lip)
            self.start(3)
            with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
                listener.bind(('127.0.0.1', 0))
                listener.listen(1)
                listener.settimeout(3)
                os.environ['SRANIPAL_LINUX_MASTER_PORT'] = str(listener.getsockname()[1])
                eye = pool.submit(self.lib.Initial, 2, None)
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(3)
                    self.assertEqual(peer.recv(8, socket.MSG_WAITALL), b'\0SP\0\0\x30\0\0')
                    lip.frame = 72
                    publish(lip)
                    status, out, _, present = self.read_lip()
                    self.assertEqual((status, out.frame, present), (0, 72, 0))
                    self.assertFalse(eye.done(), 'Facial read waited for the eye handshake timeout')
                self.assertNotEqual(eye.result(timeout=3), 0)
