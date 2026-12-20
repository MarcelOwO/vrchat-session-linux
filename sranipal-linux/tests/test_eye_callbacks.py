"""Local frame callback bridge tests; no headset access."""
import ctypes as C
import os
import tempfile
import threading
import time
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch
from sranipal_linux.frames import EyeData,EyeDataV2,publish

class EyeCallbackTests(unittest.TestCase):
    def setUp(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        self.lib=C.CDLL(library);self.lib.Initial.argtypes=[C.c_int32,C.c_void_p];self.lib.Release.argtypes=[C.c_int32]
        for name in ('RegisterEyeDataCallback','UnregisterEyeDataCallback','RegisterEyeDataCallback_v2','UnregisterEyeDataCallback_v2'):
            getattr(self.lib,name).argtypes=[C.c_void_p]
        self.tmp=tempfile.TemporaryDirectory();self.env=patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':self.tmp.name, 'SRANIPAL_LINUX_HID_NODE':'frame'})
        self.env.start();self.lib.Release(0);self.lib.Release(2)
    def tearDown(self):
        self.lib.Release(0);self.lib.Release(2);self.env.stop();self.tmp.cleanup()
    def init(self):
        publish(EyeDataV2());self.assertEqual(self.lib.Initial(0,None),0);self.assertEqual(self.lib.Initial(2,None),0)
    def prime_hosted_prediction(self, samples, frame, auxiliary, expected):
        # Camera and predictor subscribers are independent. A camera event may
        # legitimately use the prior DLL-lifetime prediction cache. Establish
        # the desired cache through observed callbacks before exact assertions.
        deadline = time.monotonic()+1
        while time.monotonic() < deadline:
            publish(frame, eye_aux=auxiliary)
            actual = samples.get(timeout=max(.01, deadline-time.monotonic()))
            if actual == expected:
                return
        self.fail(f'Hosted predictor cache did not reach {expected!r}; last callback {actual!r}')
    def test_delivery_deduplication_and_unregister(self):
        self.init();v1=[];v2=[];got1=threading.Event();got2=threading.Event()
        @C.CFUNCTYPE(None,C.POINTER(EyeData))
        def callback1(ptr):
            if ptr.contents.frame_sequence>=100:v1.append(ptr.contents.frame_sequence);got1.set()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback2(ptr):
            if ptr.contents.frame_sequence>=100:v2.append((ptr.contents.frame_sequence,ptr.contents.left_expression.wide));got2.set()
        p1=C.cast(callback1,C.c_void_p);p2=C.cast(callback2,C.c_void_p)
        self.assertEqual(self.lib.RegisterEyeDataCallback(p1),0)
        self.assertEqual(self.lib.RegisterEyeDataCallback_v2(p2),0)
        self.assertEqual(self.lib.RegisterEyeDataCallback_v2(p2),0)
        frame=EyeDataV2();frame.frame_sequence=123;frame.left_expression.wide=.75;publish(frame)
        self.assertTrue(got1.wait(1));self.assertFalse(got2.wait(.05))
        self.assertEqual(v1,[123]);self.assertEqual(v2,[])
        self.assertEqual(self.lib.UnregisterEyeDataCallback(p1),0)
        frame.frame_sequence=124;publish(frame)
        self.assertTrue(got2.wait(1));self.assertEqual(v2,[(124,.75)])
        self.assertEqual(self.lib.UnregisterEyeDataCallback_v2(p2),0)
        frame.frame_sequence=125;publish(frame);time.sleep(.05)
        self.assertEqual(v1,[123]);self.assertEqual(v2,[(124,.75)])
    def test_frame_only_callbacks_follow_measurement_validity_and_keep_last_prediction(self):
        from queue import Queue
        self.init()
        for version, structure in (('_v2', EyeDataV2), ('', EyeData)):
            samples = Queue()
            @C.CFUNCTYPE(None, C.POINTER(structure))
            def capture(ptr):
                samples.put(structure.from_buffer_copy(ptr.contents))

            register = getattr(self.lib, 'RegisterEyeDataCallback' + version)
            unregister = getattr(self.lib, 'UnregisterEyeDataCallback' + version)
            self.assertEqual(register(capture), 0)
            try:
                for i, (left, right) in enumerate(((0, 0), (1, 0), (0, 1), (2, 4), (1, 1))):
                    predicted = i == 0
                    frame = EyeDataV2(frame_sequence=100+i, timestamp=i, no_user=not bool((left | right) & 1))
                    frame.left_expression.wide = .625 if predicted else 0.
                    frame.right_expression.frown = .375 if predicted else 0.
                    frame.verbose.left.validity, frame.verbose.right.validity = left, right
                    publish(frame, eye_aux=None if predicted else bytes(frame.verbose))
                    deadline = time.monotonic() + 1
                    while (sample := samples.get(timeout=max(.01, deadline-time.monotonic()))).frame_sequence != 100+i:
                        self.assertLess(time.monotonic(), deadline)
                    self.assertEqual(sample.no_user, 1 if predicted else (left | right) & 1)
                    self.assertEqual(bytes(sample.verbose), bytes(frame.verbose))
                    if version:
                        self.assertEqual((sample.left_expression.wide, sample.right_expression.frown), (.625, .375))
            finally:
                self.assertEqual(unregister(capture), 0)

    def test_camera_only_callbacks_use_camera_validity_and_preserve_v2_expression(self):
        from queue import Queue
        from types import SimpleNamespace
        from sranipal_linux.frames import Verbose
        from sranipal_linux.runtime_host import RuntimeHost

        samples = Queue()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def modern(ptr):
            f = ptr.contents
            samples.put((f.frame_sequence, f.no_user, f.verbose.left.openness, f.left_expression.wide))
        @C.CFUNCTYPE(None,C.POINTER(EyeData))
        def legacy(ptr):
            f = ptr.contents
            samples.put((f.frame_sequence, f.no_user, f.verbose.left.openness))

        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")))
        port, _ = host.start(0,0)
        self.addCleanup(host.close)
        self.addCleanup(self.lib.SRanipalLinux_DestroyRuntimeConnection)
        self.addCleanup(self.lib.UnregisterEyeDataCallback, legacy)
        self.addCleanup(self.lib.UnregisterEyeDataCallback_v2, modern)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port),
                        SRANIPAL_LINUX_HID_NODE="frame", SRANIPAL_LINUX_EYE_ENABLED="1"):
            self.assertEqual(self.lib.Initial(2,None),0)
            self.assertEqual(self.lib.RegisterEyeDataCallback_v2(modern),0)
            frame = EyeDataV2()
            frame.frame_sequence = 10
            frame.left_expression.wide = .75
            import struct
            from sranipal_linux.frames import EYE_IMAGE_END
            predicted = [0.] * 30
            predicted[4] = .75
            self.prime_hosted_prediction(samples, frame,
                bytes(EYE_IMAGE_END)+struct.pack('<30f', *predicted), (10,0,0,.75))
            self.assertEqual(self.lib.Release(2),0)
            with patch.dict(os.environ, SRANIPAL_LINUX_HID_NODE="invalid-node"):
                frame.left_expression.wide = .125
                frame.verbose.left.openness = .25
                camera = Verbose()
                camera.left.openness = .5
                for version, callback in ((2,modern), (0,legacy)):
                    self.assertEqual(self.lib.Initial(version,None),0)
                    register = self.lib.RegisterEyeDataCallback_v2 if version else self.lib.RegisterEyeDataCallback
                    self.assertEqual(register(callback),0)
                    try:
                        for left, right in ((0,0), (2,4), (0,1), (1,0)):
                            frame.frame_sequence += 1
                            camera.left.validity, camera.right.validity = left, right
                            publish(frame, eye_aux=bytes(camera)+bytes(20024))
                            sample = samples.get(timeout=1)
                            # A new registration may observe the previous publication.
                            if sample[0] < frame.frame_sequence:
                                sample = samples.get(timeout=1)
                            expected = (frame.frame_sequence, (left | right) & 1, .5)
                            self.assertEqual(sample, expected + ((.75,) if version else ()))
                    finally:
                        self.lib.Release(version)

    def test_hosted_callbacks_stop_when_other_version_stops_shared_camera(self):
        from queue import Queue, Empty
        import struct
        from types import SimpleNamespace
        from sranipal_linux.frames import EYE_IMAGE_END
        from sranipal_linux.runtime_host import RuntimeHost

        samples = Queue()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback(pointer):
            samples.put((pointer.contents.frame_sequence, pointer.contents.verbose.left.openness))

        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')))
        port, _ = host.start(0,0)
        self.addCleanup(host.close)
        self.addCleanup(self.lib.SRanipalLinux_DestroyRuntimeConnection)
        self.addCleanup(self.lib.UnregisterEyeDataCallback_v2, callback)
        raw = [0.] * 30
        raw[2] = .375
        auxiliary = bytes(EYE_IMAGE_END) + struct.pack('<30f', *raw)
        frame = EyeDataV2()
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED='1'):
            self.assertEqual(self.lib.Initial(0,None),0)
            self.assertEqual(self.lib.Initial(2,None),0)
            self.assertEqual(self.lib.RegisterEyeDataCallback_v2(callback),0)
            frame.frame_sequence = 101
            self.prime_hosted_prediction(samples, frame, auxiliary, (101,.375))
            self.assertEqual(self.lib.Release(0),0)
            frame.frame_sequence = 102
            publish(frame,eye_aux=auxiliary)
            with self.assertRaises(Empty):
                samples.get(timeout=.06)
            self.assertEqual(self.lib.Initial(0,None),0)
            frame.frame_sequence = 103
            publish(frame,eye_aux=auxiliary)
            deadline = time.monotonic()+1
            while True:
                sample = samples.get(timeout=max(.01,deadline-time.monotonic()))
                if sample[0] == 103:
                    break
                self.assertEqual(sample,(102,.375))
            self.assertEqual(sample,(103,.375))
            self.assertEqual(self.lib.UnregisterEyeDataCallback_v2(callback),0)

    def test_equal_timestamps_deliver_each_distinct_publication_once(self):
        from queue import Queue, Empty
        self.init()
        seen=Queue()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback(ptr):
            if ptr.contents.frame_sequence==17:
                seen.put(ptr.contents.verbose.left.openness)
        pointer=C.cast(callback,C.c_void_p)
        self.assertEqual(self.lib.RegisterEyeDataCallback_v2(pointer),0)
        try:
            frame=EyeDataV2()
            frame.frame_sequence=17
            frame.timestamp=12345
            with patch('sranipal_linux.frames.time.monotonic_ns',return_value=time.monotonic_ns()):
                for openness in (.25,.75,.5):
                    frame.verbose.left.openness=openness
                    publish(frame)
                    self.assertEqual(seen.get(timeout=1),openness)
            with self.assertRaises(Empty):seen.get(timeout=.04)
        finally:self.lib.UnregisterEyeDataCallback_v2(pointer)

    def test_callback_watch_follows_replaced_frame_directory(self):
        from pathlib import Path
        from queue import Queue
        root = Path(self.tmp.name)/'stream'
        def wait_for_watch(inode):
            target = f'ino:{inode:x}'
            deadline = time.monotonic()+2
            while time.monotonic()<deadline:
                for fd in Path('/proc/self/fdinfo').iterdir():
                    try:
                        if any(target in line.split() for line in fd.read_text().splitlines()
                               if line.startswith('inotify wd:')):
                            return
                    except FileNotFoundError:
                        pass
                time.sleep(.01)
            self.fail(f'Missing kernel watch for directory inode {inode}')
        received = Queue()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback(ptr):
            received.put(ptr.contents.frame_sequence)
        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(root)):
            self.init()
            self.assertEqual(self.lib.RegisterEyeDataCallback_v2(callback),0)
            try:
                wait_for_watch(root.stat().st_ino)
                self.assertEqual(received.get(timeout=1),0)
                root.rename(root.with_name('old-stream'))
                time.sleep(.3)
                root.mkdir()
                wait_for_watch(root.stat().st_ino)
                frame = EyeDataV2()
                frame.frame_sequence = 41
                publish(frame)
                self.assertEqual(received.get(timeout=1),41)
            finally:
                self.lib.UnregisterEyeDataCallback_v2(callback)

    def test_reregistered_callback_skips_previous_registration_frame(self):
        from queue import Queue
        self.init()
        entered, resume = threading.Event(), threading.Event()
        received = Queue()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def first(ptr):
            if ptr.contents.frame_sequence == 40:
                entered.set()
                resume.wait(3)
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def second(ptr):
            if ptr.contents.frame_sequence >= 40:
                received.put(ptr.contents.frame_sequence)
        register = self.lib.RegisterEyeDataCallback_v2
        unregister = self.lib.UnregisterEyeDataCallback_v2
        self.assertEqual(register(first), 0)
        self.assertEqual(register(second), 0)
        try:
            frame = EyeDataV2()
            frame.frame_sequence = 40
            publish(frame)
            self.assertTrue(entered.wait(1))
            self.assertEqual(unregister(second), 0)
            self.assertEqual(register(second), 0)
            frame.frame_sequence = 41
            publish(frame)
            resume.set()
            self.assertEqual(received.get(timeout=1), 41)
        finally:
            resume.set()
            unregister(first)
            unregister(second)

    def test_unregister_waits_for_running_callback(self):
        self.init();started=threading.Event();release=threading.Event();finished=threading.Event()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback(_):started.set();release.wait(1)
        pointer=C.cast(callback,C.c_void_p);self.assertEqual(self.lib.RegisterEyeDataCallback_v2(pointer),0)
        frame=EyeDataV2();frame.frame_sequence=99;publish(frame);self.assertTrue(started.wait(1))
        def unregister():self.lib.UnregisterEyeDataCallback_v2(pointer);finished.set()
        thread=threading.Thread(target=unregister);thread.start()
        self.assertFalse(finished.wait(.03));release.set();self.assertTrue(finished.wait(1));thread.join()
    def test_callback_can_unregister_itself(self):
        self.init();done=threading.Event();result=[];pointer=None
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback(_):result.append(self.lib.UnregisterEyeDataCallback_v2(pointer));done.set()
        pointer=C.cast(callback,C.c_void_p);self.assertEqual(self.lib.RegisterEyeDataCallback_v2(pointer),0)
        frame=EyeDataV2();frame.frame_sequence=56;publish(frame)
        self.assertTrue(done.wait(1));self.assertEqual(result,[0])
    def test_release_clears_registrations_before_reinitialization(self):
        self.init();values=[];got=threading.Event()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback(ptr):
            if ptr.contents.frame_sequence>=200:values.append(ptr.contents.frame_sequence);got.set()
        pointer=C.cast(callback,C.c_void_p)
        self.assertEqual(self.lib.RegisterEyeDataCallback_v2(pointer),0)
        frame=EyeDataV2();frame.frame_sequence=200;publish(frame)
        self.assertTrue(got.wait(1));self.assertEqual(self.lib.Release(2),0)
        self.assertEqual(self.lib.Initial(2,None),0)
        frame.frame_sequence=201;publish(frame);time.sleep(.05)
        self.assertEqual(values,[200])
    def test_null_and_uninitialized_are_rejected(self):
        for name in ('RegisterEyeDataCallback', 'UnregisterEyeDataCallback',
                     'RegisterEyeDataCallback_v2', 'UnregisterEyeDataCallback_v2'):
            self.assertEqual(getattr(self.lib, name)(None), -2)
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def callback(_):pass
        self.assertEqual(self.lib.RegisterEyeDataCallback_v2(C.cast(callback,C.c_void_p)),-2)

        self.init()
        self.assertEqual(self.lib.RegisterEyeDataCallback_v2(None),1004)

    def test_more_than_64_callbacks_deliver_and_release_clears_all(self):
        self.init();seen=[];done=threading.Event();callbacks=[]
        def make_callback(index):
            @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
            def callback(ptr):
                if ptr.contents.frame_sequence>=303:
                    seen.append((index,ptr.contents.frame_sequence))
                    if len(seen) in (80,159):done.set()
            return callback
        for index in range(80):
            callback=make_callback(index);callbacks.append(callback)
            self.assertEqual(self.lib.RegisterEyeDataCallback_v2(C.cast(callback,C.c_void_p)),0)
        frame=EyeDataV2();frame.frame_sequence=303;publish(frame)
        self.assertTrue(done.wait(2));self.assertEqual(sorted(seen),[(index,303) for index in range(80)])
        done.clear()
        self.assertEqual(self.lib.UnregisterEyeDataCallback_v2(C.cast(callbacks[79],C.c_void_p)),0)
        frame.frame_sequence=304;publish(frame)
        self.assertTrue(done.wait(2))
        self.assertEqual(sorted(pair for pair in seen if pair[1]==304),[(index,304) for index in range(79)])
        self.assertEqual(self.lib.Release(2),0);self.assertEqual(self.lib.Initial(2,None),0)
        frame.frame_sequence=305;publish(frame);time.sleep(.05)
        self.assertEqual(len(seen),159)

    def test_host_restart_retires_old_callbacks_and_pending_dispatch(self):
        from types import SimpleNamespace
        from sranipal_linux.frames import EYE_PREDICTION_END
        from sranipal_linux.runtime_host import RuntimeHost
        service=SimpleNamespace(state=SimpleNamespace(value="streaming"))
        first=RuntimeHost(service)
        master,_=first.start(0,0)
        self.addCleanup(first.close)
        self.addCleanup(self.lib.SRanipalLinux_DestroyRuntimeConnection)
        entered=threading.Event()
        resume=threading.Event()
        delivered=threading.Event()
        seen=[]
        @C.CFUNCTYPE(None,C.POINTER(EyeData))
        def blocking(ptr):
            entered.set()
            resume.wait(3)
        @C.CFUNCTYPE(None,C.POINTER(EyeData))
        def legacy(ptr):
            seen.append(('v1',ptr.contents.frame_sequence))
            delivered.set()
        @C.CFUNCTYPE(None,C.POINTER(EyeDataV2))
        def modern(ptr):
            seen.append(('v2',ptr.contents.frame_sequence))
            delivered.set()
        self.addCleanup(self.lib.UnregisterEyeDataCallback, blocking)
        self.addCleanup(self.lib.UnregisterEyeDataCallback, legacy)
        self.addCleanup(self.lib.UnregisterEyeDataCallback_v2, modern)
        with patch.dict(os.environ,SRANIPAL_LINUX_MASTER_PORT=str(master),SRANIPAL_LINUX_EYE_ENABLED="1"):
            self.assertEqual(self.lib.Initial(0,None),0)
            self.assertEqual(self.lib.RegisterEyeDataCallback(C.cast(blocking,C.c_void_p)),0)
            self.assertEqual(self.lib.RegisterEyeDataCallback(C.cast(legacy,C.c_void_p)),0)
            frame=EyeDataV2();frame.frame_sequence=10
            publish(frame,eye_aux=bytes(EYE_PREDICTION_END))
            try:
                self.assertTrue(entered.wait(1))
                first.close()
                second=RuntimeHost(service)
                second.start(master,0)
                self.addCleanup(second.close)
                self.assertEqual(self.lib.Initial(0,None),0)
                self.assertEqual(self.lib.Initial(2,None),0)
                self.assertEqual(self.lib.RegisterEyeDataCallback_v2(C.cast(modern,C.c_void_p)),0)
                frame.frame_sequence=11
                publish(frame,eye_aux=bytes(EYE_PREDICTION_END))
            finally:
                resume.set()
            try:
                self.assertTrue(delivered.wait(1))
                self.assertEqual(seen,[('v2',11)])
            finally:
                self.lib.Release(0)
                self.lib.Release(2)
