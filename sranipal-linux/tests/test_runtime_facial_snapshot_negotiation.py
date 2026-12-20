"""Private facial snapshot registration preserves the original and Rust wire formats."""
import struct
import unittest

from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests
from test_runtime_server import Backend


class SnapshotPeer(Backend):
    facial_snapshot_supported = True

    def facial_snapshot(self, pid, camera, predictor):
        self.calls.append(('snapshot', pid, camera, predictor))
        return 0, b'frame'


class FacialNegotiationTests(unittest.TestCase):
    def test_capability_is_scoped_to_the_registered_process_and_connection(self):
        backend = SnapshotPeer()
        first, second = ContextRequests(backend), ContextRequests(backend)

        def register(context, marker=0x4c46, suffix=b'0.1.0-linux;SRSNAP1'):
            return context.handle(RuntimeRequestHeader(7, 1, 1, 0, 0, marker).encode() + suffix)

        def snapshot(context, pid=7, kind=3):
            return context.handle(RuntimeRequestHeader(pid, 2, 0x4c53, 4, 5, kind).encode())

        self.assertEqual(register(first), struct.pack('<Hi', 1, -2))
        backend.status = 0
        for marker, version in ((0, b'1.3.1.1'), (0, b'0.1.0-linux;SRSNAP1'), (0x4c46, b'other')):
            self.assertEqual(register(first, marker, version), struct.pack('<Hi', 1, 0))
            self.assertEqual(snapshot(first), struct.pack('<Hi', 2, -2))
        self.assertEqual(register(first), struct.pack('<Hi', 1, 0) + b'SRLIP001')
        self.assertEqual(snapshot(first, pid=8), struct.pack('<Hi', 2, -2))
        self.assertEqual(snapshot(second), struct.pack('<Hi', 2, -2))
        self.assertEqual(snapshot(first, kind=2), struct.pack('<Hi', 2, 1))
        self.assertEqual(snapshot(first), struct.pack('<Hi', 2, 0) + b'frame')
        self.assertEqual(backend.calls[-1], ('snapshot', 7, 4, 5))
        with self.assertRaises(ValueError):
            first.handle(RuntimeRequestHeader(7, 2, 0x4c53, 4, 5, 3).encode() + b'x')
        first.handle(RuntimeRequestHeader(7, 9, 2).encode())
        self.assertEqual(snapshot(first), struct.pack('<Hi', 2, -2))
        backend.facial_snapshot_supported = False
        self.assertEqual(register(first), struct.pack('<Hi', 1, 0))
        self.assertEqual(snapshot(first), struct.pack('<Hi', 2, -2))

    def test_eye_layout_and_camera_only_snapshot_require_negotiated_pid(self):
        class Peer(SnapshotPeer):
            eye_snapshot_supported = True

            def eye_snapshot(self, pid, camera, predictor):
                self.calls.append(('eye', pid, camera, predictor))
                return 0, b'eyes'

            def eye_image_capability(self, pid, camera):
                self.calls.append(('eye-layout', pid, camera))
                return 0, True

            def get_bool(self, camera, parameter):
                return 1, False

        for facial in (False, True):
            with self.subTest(facial=facial):
                peer = Peer()
                peer.status, peer.facial_snapshot_supported = 0, facial
                ctx = ContextRequests(peer)
                def call(pid, command, a=0, b=0, c=0, body=b''):
                    return ctx.handle(RuntimeRequestHeader(pid, 42, command, a, b, c).encode() + body)
                ok = struct.pack('<Hi', 42, 0)
                bad = struct.pack('<Hi', 42, 1)
                self.assertEqual(call(7, 19, 9, 0x5352, body=b'\0'), bad+b'\0')
                self.assertEqual(call(7, 1, c=0x4c46, body=b'0.1.0-linux;SRSNAP1'),
                                 ok+(b'SRLIP001' if facial else b'SRSNAP01'))
                if facial:
                    self.assertEqual(call(7, 19, 9, 0x5352, body=b'\0'), bad+b'\0')
                    self.assertEqual(call(7, 0x4c53, 9, 15, 2), bad)
                    self.assertEqual(call(8, 0x4c53, c=0x4c45), struct.pack('<Hi', 42, -2))
                    self.assertEqual(call(7, 0x4c53, c=0x4c45), ok)
                self.assertEqual(call(8, 19, 9, 0x5352, body=b'\0'), bad+b'\0')
                self.assertEqual(call(7, 19, 9, 0x5352, body=b'\0'), ok+b'\1')
                self.assertEqual(peer.calls[-1], ('eye-layout', 7, 9))
                for predictor in (0xffff, 15):
                    self.assertEqual(call(7, 0x4c53, 9, predictor, 2), ok+b'eyes')
                    self.assertEqual(peer.calls[-1], ('eye', 7, 9, predictor))
                self.assertEqual(call(7, 0x4c53, 4, 5, 3), ok+b'frame' if facial else bad)
                self.assertEqual(call(7, 2), ok)
                self.assertEqual(call(7, 19, 9, 0x5352, body=b'\0'), bad+b'\0')
