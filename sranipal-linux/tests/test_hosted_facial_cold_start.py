"""Public lip SDK startup while the combined host is still awaiting its first camera frame."""
import ctypes as C
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import time
from types import SimpleNamespace
import unittest

from sranipal_linux.facial_input import FacialInputServer
from sranipal_linux.frames import LipDataV1, LipDataV2, LipWire, publish
from sranipal_linux.runtime_host import RuntimeHost
from test_hosted_facial_host import HostFixture, image_sample, raw_sample


@contextmanager
def announcement(directory, name='lip-both.ready'):
    with (Path(directory) / name).open('wb') as record:
        fcntl.flock(record, fcntl.LOCK_EX)
        record.write(b'SRLIPC01')
        record.flush()
        yield


class CombinedFacialColdStart(HostFixture):
    def start_combined(self, *, raw=True):
        eye = SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=SimpleNamespace())
        self.start_host(RuntimeHost(eye, external_face=True, external_face_input=raw))

    def test_file_host_requires_live_version_specific_announcements(self):
        self.start_combined(raw=False)
        for name, available in [('lip-v1.ready', {9, 10}), ('lip.ready', {9, 15}), ('lip-both.ready', {9, 10, 15})]:
            with self.subTest(name=name), announcement(self.directory, name):
                self.assertEqual({kind for kind in (9, 10, 15) if self.host._module_available(kind)}, available)
            self.assertFalse(any(self.host._module_available(kind) for kind in (9, 10, 15)))

    @unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'native SDK required')
    def test_cold_registration_survives_first_raw_frame_and_rejects_unbound_replacement(self):
        self.start_combined()
        sdk = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        os.environ['SRANIPAL_LINUX_MASTER_PORT'] = str(self.master)
        self.resources.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)
        server = FacialInputServer('cold camera', directory=self.directory).start()
        self.resources.callback(server.close)
        self.wait_for(lambda: self.host.facial_input_status()['connected'], 'raw transport handshake')
        for module in (1, 3):
            self.assertEqual(sdk.Initial(module, None), 1023)
        getters = ((1, sdk.GetLipData, LipDataV1), (3, sdk.GetLipData_v2, LipDataV2))
        with announcement(self.directory):
            for module, get, cls in getters:
                self.assertEqual(sdk.Initial(module, None), 0)
                self.resources.callback(sdk.Release, module)
                record = cls(frame=765, time=432)
                original = bytes(record)
                self.assertEqual(get(C.byref(record)), 13)
                self.assertEqual(bytes(record), original)
            # The camera publishes SDK output before its raw packet reaches this host.
            self.poison()
        self.assertTrue(all(self.host._module_available(kind) for kind in (9, 10, 15)))
        for _, get, cls in getters:
            self.assertEqual(get(C.byref(cls())), 13)
        stamp = time.monotonic_ns()
        server.publish(image_sample(7), raw_sample(7), timestamp_ms=71, published_ns=stamp, generation=0)
        self.wait_for(lambda: self.host._facial_last_input_ns == stamp, 'first raw input')
        for _, get, cls in getters:
            image = (C.c_ubyte * 320000)()
            record = cls(image=C.addressof(image))
            self.assertEqual(get(C.byref(record)), 0)
            self.assertEqual((record.frame, record.time, bytes(image)), (1, 71, image_sample(7)))
        # A camera unplug retires the capture without terminating its CLI or listener.
        server.retire_generation()
        self.wait_for(lambda: self.host._facial_last_input_ns is None, 'camera loss delivered to host')
        self.assertFalse(server.publish(image_sample(7), raw_sample(7), timestamp_ms=72,
                                        published_ns=time.monotonic_ns(), generation=0))
        for _, get, cls in getters:
            record = cls(frame=765, time=432)
            original = bytes(record)
            self.assertEqual(get(C.byref(record)), 13)
            self.assertEqual(bytes(record), original)
        self.wait_for(lambda: server.snapshot()['clients'] == 1, 'same endpoint reconnected')
        generation = server.next_generation()
        stamp = time.monotonic_ns()
        server.publish(image_sample(8), raw_sample(8), timestamp_ms=81, published_ns=stamp, generation=generation)
        self.wait_for(lambda: self.host._facial_last_input_ns == stamp, 'replacement camera frame')
        for _, get, cls in getters:
            image = (C.c_ubyte * 320000)()
            record = cls(image=C.addressof(image))
            self.assertEqual(get(C.byref(record)), 0)
            # The retained SDK predictor advances even as the camera reopens.
            self.assertEqual((record.frame, record.time), (2, 81))
            self.assertEqual(bytes(image), image_sample(8))
        server.close()
        self.wait_for(lambda: self.host._facial_last_input_ns is None, 'disconnected raw producer')
        replacement = FacialInputServer('different camera', directory=self.directory).start()
        self.resources.callback(replacement.close)
        self.wait_for(lambda: self.host.facial_input_status()['connected'], 'replacement handshake')
        self.poison()
        with announcement(self.directory):
            self.assertFalse(any(self.host._module_available(kind) for kind in (9, 10, 15)))
            for _, get, cls in getters:
                self.assertEqual(get(C.byref(cls())), 13)

    def test_raw_host_cannot_admit_a_disconnected_file_only_producer(self):
        self.start_combined()
        with announcement(self.directory):
            publish(LipWire())
            self.assertFalse(any(self.host._module_available(kind) for kind in (9, 10, 15)))
