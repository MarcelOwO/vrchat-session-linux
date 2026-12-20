import os
from pathlib import Path
import struct
import time
from types import SimpleNamespace

from sranipal_linux.facial_snapshot import FacialSnapshot
from sranipal_linux.frames import LipWire, publish
from sranipal_linux.hosted_facial import HostedFacialSnapshot
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand
from test_hosted_facial_host import HostFixture
from test_runtime_global_modules import WireClient


class HostedFacialSnapshotTests(HostFixture):
    @staticmethod
    def prediction(i):
        fields = (struct.pack('<60f', *([.25] * 60)), bytes([i]) * 320000,
                  struct.pack('<i', i), struct.pack('<i', i * 20))
        return HostedFacialSnapshot(15, fields, i, time.monotonic_ns())

    def test_selects_one_prediction_history_and_recovers_when_its_output_disappears(self):
        cache = FacialSnapshot()
        def continuous(i, *, preview=True):
            wire = LipWire(frame=i + 200, time=i * 20)
            wire.weights[0] = .75
            picture = bytes([i]) * 320000 if preview else None
            publish(wire, self.directory, preview=picture)
            return bytes(wire) + (picture or b'')
        first = continuous(1)
        self.assertEqual(cache.read(self.directory, 1, self.prediction(1)), first)
        # New file arrives before its corresponding raw packet.
        third = continuous(3)
        self.assertEqual(cache.read(self.directory, 1, self.prediction(2)), first)
        self.assertEqual(cache.read(self.directory, 1, self.prediction(3)), third)
        (Path(self.directory) / 'lip.frame').unlink()
        def projected(i):
            sample = self.prediction(i)
            weights, image, sequence, timestamp = sample.fields
            self.assertEqual(cache.read(self.directory, 1, sample), sequence + timestamp + weights + image)
        projected(4)
        continuous(5)
        projected(5)
        sixth = continuous(6, preview=False)
        self.assertEqual(cache.read(self.directory, 2, self.prediction(6)), sixth)

    def test_file_snapshot_requires_registered_owner_running_link_and_current_context(self):
        eye = SimpleNamespace(state=SimpleNamespace(value='streaming'))
        self.start_host(RuntimeHost(eye, external_face=True))
        def offer(peer):
            self.assertEqual(peer.request(1, 0, 0, 0x4c46, payload=b'0.1.0-linux;SRSNAP1'), (0, b'SRLIP001'))
        offer(self.client)
        wire = LipWire(frame=18, time=221)
        image = b'v' * 320000
        publish(wire, self.directory, preview=image)
        camera, predictor = self.create(9), self.create(15)
        def read(peer):
            return peer.request(0x4c53, camera, predictor, 3)
        self.assertEqual(read(self.client), (13, b''))
        self.assertEqual(self.client.request(16, camera, predictor, 1)[0], 0)
        self.assertEqual(read(self.client), (0, bytes(wire) + image))
        other = WireClient(self.master, os.getpid() + 898)
        self.resources.callback(other.close)
        offer(other)
        self.assertEqual(read(other), (-1, b''))
        self.assertEqual(self.client.command(ModuleCommand.STOP, predictor), 0)
        self.assertEqual(read(self.client), (-1, b''))
        self.assertEqual(other.request(2)[0], 0)
        offer(other)
        self.assertEqual(read(self.client), (-2, b''))
