"""Public eye callback registration using a private ViveSR master and PUB peers."""
from contextlib import contextmanager, ExitStack
import ctypes as C
import os
from queue import Empty, Queue
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch

from sranipal_linux.frames import EyeData, EyeDataV2
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests
from test_native_callback_subscriptions import ControlledPublications, camera


@unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'Select the compiled Linux SDK')
class NativeCallbackRegistrationTests(unittest.TestCase):
    @contextmanager
    def peer(self, selector, *, pro_eye=True, initialize=True):
        """Keep each scenario's SDK context, module IDs, ports and frames private."""
        with ExitStack() as cleanup:
            directory = cleanup.enter_context(tempfile.TemporaryDirectory())
            env = {key: value for key, value in os.environ.items() if not key.startswith('SRANIPAL_LINUX_')}
            env.update(SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_EYE_ENABLED='1',
                       SRANIPAL_LINUX_HID_NODE='frame' if pro_eye else 'invalid-node')
            cleanup.enter_context(patch.dict(os.environ, env, clear=True))
            lib = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
            lib.SRanipalLinux_DestroyRuntimeConnection()
            lib.Initial.argtypes = [C.c_int32, C.c_void_p]
            lib.Release.argtypes = [C.c_int32]
            suffix = '_v2' if selector == 2 else ''
            register = getattr(lib, 'RegisterEyeDataCallback' + suffix)
            unregister = getattr(lib, 'UnregisterEyeDataCallback' + suffix)
            register.argtypes = unregister.argtypes = [C.c_void_p]
            host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')))
            pubs = ControlledPublications()
            pubs.install(cleanup)
            master, _ = host.start(0, 0)
            cleanup.callback(host.close)
            cleanup.callback(pubs.stopping.set)
            cleanup.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master)))
            cleanup.callback(lib.SRanipalLinux_DestroyRuntimeConnection)
            calls, module_ids = [], []
            samples = Queue()
            frame_type = EyeDataV2 if selector == 2 else EyeData
            callback_type = C.CFUNCTYPE(None, C.POINTER(frame_type))
            def make_callback(label):
                @callback_type
                def callback(frame):
                    samples.put((label, frame.contents.frame_sequence))
                return callback
            a, b = make_callback('a'), make_callback('b')
            script = SimpleNamespace(lib=lib, register=register, unregister=unregister, a=a, b=b,
                                     samples=samples, pubs=pubs, calls=calls, module_ids=module_ids,
                                     on_info=None)
            original = ContextRequests.handle
            def handle(context, packet):
                header = RuntimeRequestHeader.decode(packet[:14])
                if header.command == 21:
                    with host._lock:
                        kind = host._module_registry.kind_for_handle(header.field0)
                    calls.append(kind)
                    module_ids.append(header.field0)
                    if script.on_info is not None:
                        status = script.on_info(kind)
                        if status is not None:
                            # Zero PUB port, even for a successful INFO reply.
                            return struct.pack('<Hi20x', header.sequence, status)
                return original(context, packet)
            cleanup.enter_context(patch.object(ContextRequests, 'handle', handle))
            if initialize:
                cleanup.callback(lib.Release, selector)
                self.assertEqual(lib.Initial(selector, None), 0)
            else:
                self.assertEqual(lib.CreateRuntimeConnection(), 0)
            calls.clear()
            module_ids.clear()
            yield script

    def test_register_waits_for_module_info_and_propagates_rejection(self):
        for selector, predictor in ((0, 12), (2, 14)):
            with self.subTest(selector=selector), self.peer(selector) as peer:
                arrived, allow_reply, returned = (threading.Event() for _ in range(3))
                results = []
                def delay_predictor(kind):
                    if kind == predictor:
                        arrived.set()
                        allow_reply.wait(2)
                        return 1026
                    return None
                peer.on_info = delay_predictor
                def register():
                    results.append(peer.register(peer.a))
                    returned.set()
                caller = threading.Thread(target=register, daemon=True)
                caller.start()
                try:
                    self.assertTrue(arrived.wait(2), 'Missing predictor INFO request')
                    self.assertFalse(returned.wait(.04), 'Register returned before the INFO response')
                finally:
                    allow_reply.set()
                    caller.join(2)
                self.assertEqual(results, [1026])
                self.assertEqual(peer.calls, [11, predictor])

    def test_retries_after_either_failure_and_retires_only_the_last_pointer(self):
        for selector, predictor in ((0, 12), (2, 14)):
            with self.subTest(selector=selector), self.peer(selector) as peer:
                self.assertEqual(peer.unregister(peer.a), 1)
                self.assertEqual(peer.calls, [])
                peer.on_info = lambda kind: 1036 if kind == 11 else None
                self.assertEqual(peer.register(peer.a), 1036)
                self.assertEqual(peer.calls, [11])
                peer.on_info = lambda kind: 1026 if kind == predictor else None
                self.assertEqual(peer.register(peer.a), 1026)
                self.assertEqual(peer.calls, [11, 11, predictor])
                peer.on_info = None
                self.assertEqual(peer.register(peer.b), 0)
                self.assertEqual(peer.register(peer.b), 0)
                self.assertEqual(peer.register(peer.a), 0)
                self.assertEqual(peer.calls, [11, 11, predictor, predictor])
                self.assertTrue(peer.pubs.wait(11))
                self.assertTrue(peer.pubs.wait(predictor))
                peer.pubs.publish(11, camera(42, 7, 1.))
                for label in ('b', 'a'):
                    self.assertEqual(peer.samples.get(timeout=2), (label, 42))
                self.assertEqual(peer.unregister(peer.b), 0)
                self.assertEqual(peer.unregister(peer.b), 0)
                peer.pubs.publish(11, camera(43, 8, 1.))
                self.assertEqual(peer.samples.get(timeout=2), ('a', 43))
                self.assertEqual(peer.unregister(peer.a), 0)
                self.assertEqual(peer.unregister(peer.a), 3)
                self.assertEqual(peer.register(peer.b), 0)
                self.assertEqual(peer.calls, [11, 11, predictor, predictor, 11, predictor])

    def test_successful_info_with_zero_port_accepts_null_and_camera_only(self):
        for selector in (0, 2):
            with self.subTest(selector=selector), self.peer(selector, pro_eye=False) as peer:
                peer.on_info = lambda _: 0
                self.assertEqual(peer.register(None), 0)
                self.assertEqual(peer.register(peer.a), 0)
                self.assertEqual(peer.unregister(None), 0)
                self.assertEqual(peer.unregister(peer.a), 0)
                self.assertEqual(peer.unregister(peer.a), 3)
                self.assertEqual(peer.calls, [11])

    def test_unregister_after_partial_registration_retires_the_accepted_camera(self):
        for selector, predictor in ((0, 12), (2, 14)):
            with self.subTest(selector=selector), self.peer(selector) as peer:
                peer.on_info = lambda kind: 1026 if kind == predictor else None
                self.assertEqual(peer.register(peer.a), 1026)
                # Neither pointer is in the SDK vector. The client still owns
                # the accepted camera handler; the predictor was never added.
                self.assertEqual(peer.unregister(peer.b), 1)
                self.assertEqual(peer.unregister(peer.a), 3)
                peer.on_info = None
                self.assertEqual(peer.register(peer.b), 0)
                self.assertEqual(peer.calls, [11, predictor, 11, predictor])

    def test_null_registration_does_not_hide_another_camera_callback(self):
        # Linux retains the accepted null entry but skips invoking that address.
        # The accompanying callable must still see the normal camera packet.
        for selector in (0, 2):
            with self.subTest(selector=selector), self.peer(selector, pro_eye=False) as peer:
                self.assertEqual(peer.register(None), 0)
                self.assertEqual(peer.register(peer.a), 0)
                self.assertTrue(peer.pubs.wait(11))
                peer.pubs.publish(11, camera(53, 54, 1.))
                self.assertEqual(peer.samples.get(timeout=2), ('a', 53))
                self.assertEqual(peer.calls, [11])

    def test_connection_without_eye_initialization_still_consults_the_camera(self):
        for selector in (0, 2):
            with self.subTest(selector=selector), self.peer(selector, initialize=False) as peer:
                peer.on_info = lambda _: 1011
                self.assertEqual(peer.register(peer.a), 1011)
                self.assertEqual(peer.module_ids, [0])

    def test_last_legacy_unregister_can_retire_the_camera_shared_with_v2(self):
        with self.peer(2) as peer:
            self.assertEqual(peer.lib.Initial(0, None), 0)
            legacy_register = peer.lib.RegisterEyeDataCallback
            legacy_unregister = peer.lib.UnregisterEyeDataCallback
            legacy_register.argtypes = legacy_unregister.argtypes = [C.c_void_p]
            @C.CFUNCTYPE(None, C.POINTER(EyeData))
            def legacy(frame):
                peer.samples.put(('legacy', frame.contents.frame_sequence))
            try:
                self.assertEqual(peer.register(peer.a), 0)
                self.assertEqual(legacy_register(legacy), 0)
                self.assertEqual(peer.calls, [11, 14, 12])
                self.assertTrue(peer.pubs.wait(11))
                self.assertTrue(peer.pubs.wait(12))
                peer.pubs.publish(11, camera(21, 22, 1.))
                self.assertEqual(peer.samples.get(timeout=2), ('legacy', 21))
                self.assertEqual(legacy_unregister(legacy), 0)
                # The other vector still owns a callback. Its duplicate does
                # not call the underlying camera registration again.
                self.assertEqual(peer.register(peer.a), 0)
                peer.pubs.publish(11, camera(23, 24, 1.))
                with self.assertRaises(Empty):
                    peer.samples.get(timeout=.12)
                self.assertEqual(peer.calls, [11, 14, 12])
                self.assertEqual(peer.unregister(peer.a), 3)
            finally:
                peer.lib.Release(0)

    def test_retiring_application_callback_can_reenter_the_hosted_sdk(self):
        # A lock inversion would also freeze Release during cleanup. Bound the
        # complete native scenario, including finalizers, in its own process.
        result = subprocess.run([sys.executable, __file__, '--retirement'], timeout=8,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def exercise_retirement(self):
        with self.peer(2, pro_eye=False) as peer:
            entered, resume = threading.Event(), threading.Event()
            returned, registered, self_removed = Queue(), Queue(), Queue()
            callback_type = C.CFUNCTYPE(None, C.POINTER(EyeDataV2))
            @callback_type
            def second(frame):
                self_removed.put((frame.contents.frame_sequence, peer.unregister(second)))
            @callback_type
            def first(frame):
                entered.set()
                if resume.wait(3):
                    registered.put(peer.register(second))
            self.assertEqual(peer.register(first), 0)
            self.assertTrue(peer.pubs.wait(11))
            peer.pubs.publish(11, camera(70, 10, 1.))
            self.assertTrue(entered.wait(2))
            removal = threading.Thread(target=lambda: returned.put(peer.unregister(first)), daemon=True)
            removal.start()
            try:
                # An absent pointer returns 0 while the first vector still has
                # an entry, and 3 once its last camera handler has been removed.
                end = time.monotonic() + 2
                while peer.unregister(None) != 3:
                    self.assertLess(time.monotonic(), end, 'Callback was not retired')
                    time.sleep(.001)
                self.assertTrue(returned.empty(), 'Unregister must wait for the active invocation')
            finally:
                resume.set()
            self.assertEqual(registered.get(timeout=2), 0)
            self.assertEqual(returned.get(timeout=2), 0)
            removal.join(2)
            end = time.monotonic() + 2
            while True:
                peer.pubs.publish(11, camera(71, 11, 1.))
                try:
                    self.assertEqual(self_removed.get(timeout=.05), (71, 0))
                    break
                except Empty:
                    self.assertLess(time.monotonic(), end, 'Missing callback from the new registration')
            self.assertEqual(peer.calls, [11, 11])


if __name__ == '__main__':
    if sys.argv[1:] == ['--retirement']:
        NativeCallbackRegistrationTests().exercise_retirement()
    else:
        unittest.main()
