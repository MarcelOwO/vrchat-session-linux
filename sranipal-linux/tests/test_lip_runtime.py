import ctypes as C
import os
import tempfile
import unittest
import numpy as np
from unittest.mock import patch
from sranipal_linux.lip_runtime import FacialRuntime,FacialRuntimeState
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux.frames import LipDataV2
from test_lip_capture import Backend
from test_bridge import LegacyLipData

class FacialRuntimeTests(unittest.TestCase):
    def test_retained_tracker_rejects_other_sdk_modes_before_output_or_device_open(self):
        from sranipal_linux.lip_tracker import LipTracker,LipTrackerV1,LipTrackerDual
        trackers = {1:LipTrackerV1(), 2:LipTracker(), 'both':LipTrackerDual()}
        with patch('sranipal_linux.lip_runtime.FacialCapture') as capture, patch(
                'sranipal_linux.frame_lease.FrameLease') as lease:
            for selected in trackers:
                for supplied, tracker in (*trackers.items(), ('invalid',object())):
                    if supplied == selected:
                        continue
                    with self.subTest(selected=selected,supplied=supplied), self.assertRaisesRegex(
                            ValueError,'selected SDK version'):
                        FacialRuntime.open(self.candidate(), swap_halves=False,
                                           version=selected, tracker=tracker)
            capture.assert_not_called()
            lease.assert_not_called()

    def test_recovered_tracker_matches_uninterrupted_numerical_history_for_every_mode(self):
        from sranipal_linux.lip_capture import FacialCaptureError
        from sranipal_linux.lip_runtime import FacialCameraOpenError
        from sranipal_linux.lip_tracker import LipTracker,LipTrackerV1,LipTrackerDual

        def histories(tracker):
            processors = (tracker.postprocessor,)
            if isinstance(tracker,LipTrackerDual):
                processors += (tracker.legacy_postprocessor,)
            return tuple((bytes(p.memory),p.output.tobytes()) for p in processors)

        rng = np.random.default_rng(6314)
        raw_values = rng.uniform(.3,.85,(290,30)).astype(np.float32)
        raw_values[:,0] = .95
        raw_values[225:235,0] = .1
        for version, tracker_type in ((1,LipTrackerV1),(2,LipTracker),('both',LipTrackerDual)):
            with self.subTest(version=version):
                reference = tracker_type()
                published = []
                first = FacialRuntime.open(self.candidate(), swap_halves=False, backend=Backend(),
                                           publisher=published.append, version=version)
                tracker, model = first.tracker, first.tracker.model
                pristine = histories(tracker)
                recovered = None
                self.addCleanup(first.close)
                with patch.object(tracker,'predict_image') as predict, patch.object(
                        reference,'predict_image') as expected_predict:
                    def compare(runtime,index,sequence):
                        predict.return_value = expected_predict.return_value = raw_values[index]
                        actual = runtime.step(timestamp_ms=index+100)
                        expected = reference.process_image(None,frame_sequence=sequence,timestamp_ms=index+100)
                        actual = actual if isinstance(actual,tuple) else (actual,)
                        expected = expected if isinstance(expected,tuple) else (expected,)
                        self.assertEqual(tuple(bytes(f) for f in actual),tuple(bytes(f) for f in expected))
                        self.assertEqual(histories(tracker),histories(reference))

                    for index in range(200):
                        compare(first,index,index+1)
                    self.assertNotEqual(histories(tracker),pristine)
                    self.assertTrue(tracker.postprocessor.expressions_active)
                    retained = histories(tracker)
                    publications = len(published)
                    with patch.object(first.capture,'read',side_effect=FacialCaptureError('disconnected')):
                        with self.assertRaisesRegex(FacialCaptureError,'disconnected'):
                            first.step(timestamp_ms=300)
                    first.close()
                    self.assertEqual(histories(tracker),retained)
                    self.assertEqual(len(published),publications)
                    with patch('sranipal_linux.lip_tracker.LegacyModel',side_effect=AssertionError('model reloaded')):
                        with patch('sranipal_linux.lip_runtime.FacialCapture',side_effect=OSError('still missing')):
                            with self.assertRaises(FacialCameraOpenError):
                                FacialRuntime.open(self.candidate(),swap_halves=False,version=version,
                                                   tracker=tracker,publisher=published.append)
                        self.assertEqual(histories(tracker),retained)
                        recovered = FacialRuntime.open(self.candidate(),swap_halves=True,version=version,
                                                       tracker=tracker,backend=Backend(),publisher=published.append)
                    self.addCleanup(recovered.close)
                    self.assertIs(recovered.tracker,tracker)
                    self.assertIs(recovered.tracker.model,model)
                    self.assertEqual(histories(tracker),retained)
                    # Camera counters restart while the prediction module stays alive.
                    for index in range(200,len(raw_values)):
                        compare(recovered,index,index-199)
                    self.assertTrue(tracker.postprocessor.expressions_active)
                recovered.close()
                fresh = FacialRuntime.open(self.candidate(),swap_halves=False,version=version,
                                           backend=Backend(),publisher=published.append)
                with fresh:
                    self.assertIsNot(fresh.tracker,tracker)
                    self.assertEqual(histories(fresh.tracker),pristine)

    def test_sdk_counter_is_independent_of_capture_sequence_and_wraps(self):
        runtime=FacialRuntime.open(self.candidate(),swap_halves=False,backend=Backend(),publisher=lambda _:None)
        try:
            runtime.capture.sequence=50
            self.assertEqual(runtime.step(timestamp_ms=123).frame,1)
            runtime.source_frame_counter=0x7fffffff
            self.assertEqual(runtime.step(timestamp_ms=124).frame,-(1<<31))
            runtime.source_frame_counter=0xffffffff
            self.assertEqual(runtime.step(timestamp_ms=125).frame,0)
        finally:runtime.close()
    def test_uvc_mode_query_is_applied_before_simulated_streaming(self):
        from test_lip_v4l2 import Driver,S_FMT
        d=Driver()
        def mode(candidate,fd):
            self.assertEqual(fd,42);self.assertNotIn(S_FMT,d.calls)
            return True
        def capture(candidate,**kwargs):return d.capture(**kwargs)
        with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture',side_effect=capture),patch('sranipal_linux.lip_uvc.query_candidate_packing',side_effect=mode):
            runtime=FacialRuntime.open(self.candidate(),swap_halves='query-uvc',capture_backend='v4l2',publisher=lambda _:None)
            try:
                self.assertTrue(runtime.swap_halves)
                self.assertEqual(runtime.step(timestamp_ms=1).frame,1)
            finally:runtime.close()
        self.assertEqual(d.closed,[42])

    def test_configured_camera_selects_packing_before_enabling_and_publishes_both_previews(self):
        from test_lip_v4l2 import Driver, STREAMON, STREAMOFF, S_FMT
        from sranipal_linux.lip_property_call import property_header
        for swapped in (False,True):
            with self.subTest(swapped=swapped):
                driver = Driver(stride=800)
                writes = []
                previews = []
                lifecycle = []
                driver_ioctl = driver.ioctl
                def ioctl(fd, command, arg, mutate):
                    if command in (S_FMT, STREAMON, STREAMOFF):
                        lifecycle.append({S_FMT:'format', STREAMON:'video-on', STREAMOFF:'video-off'}[command])
                    driver_ioctl(fd, command, arg, mutate)
                driver.ioctl = ioctl

                class CameraProperty:
                    def negotiate(self):return 64
                    def __call__(self,header,report):
                        if header == property_header('set',0):
                            writes.append(report)
                            if report[1] == 0xab:
                                lifecycle.append(('register',report[8],report[16]))
                            elif report[1] == 0xa2:
                                lifecycle.append('packing')
                            else:
                                lifecycle.append(('switch',report[3]))
                            return 0,report
                        lifecycle.append('ack')
                        reply = bytearray(64)
                        reply[0] = 0x56
                        if writes[-1][0] == 0x51:
                            reply[17] = int(swapped)
                        return 0,bytes(reply)
                def capture(candidate, **options):
                    return driver.capture(**options)
                def publish(record, *, preview):
                    previews.append(preview)
                with patch('sranipal_linux.lip_uvc._candidate_operation',return_value=CameraProperty()), patch(
                        'sranipal_linux.lip_v4l2.FacialV4L2Capture',side_effect=capture):
                    runtime = FacialRuntime.open(self.candidate(), swap_halves='query-uvc', capture_backend='v4l2',
                                                 configure_facial_sensor=True, version='both',
                                                 publish_preview=True, publisher=publish)
                    with runtime:
                        self.assertEqual([r[:2] for r in writes], [b'\x50\xab']*11 + [b'\x51\xa2',b'\x50\x14'])
                        self.assertEqual(writes[-1][3],1)
                        self.assertIn(STREAMON, driver.calls)
                        self.assertIs(runtime.swap_halves,swapped)
                        left, right = bytes([3])*400, bytes([249])*400
                        driver.maps[0].data[:] = (left + right)*400
                        runtime.step(timestamp_ms=5)
                        expected = ((right + left) if swapped else (left + right))*400
                        self.assertEqual(previews,[expected,expected])
                    self.assertIn(STREAMOFF, driver.calls)
                    self.assertEqual([r[:4] for r in writes[-3:]],
                                     [b'\x50\x14\x00\x00',b'\x50\xab\x60\x01',b'\x50\x14\x00\x00'])
                    self.assertEqual((writes[-2][8], writes[-2][16]), (0,0))
                    self.assertEqual(lifecycle[:22:2], [('register',r[8],r[16]) for r in writes[:11]])
                    self.assertEqual(lifecycle[1:22:2], ['ack']*11)
                    self.assertEqual(lifecycle[22:], [
                        'packing','ack','format','video-on',('switch',1),'ack',
                        ('switch',0),'ack','video-off',('register',0,0),'ack',('switch',0),'ack'
                    ])
                    self.assertEqual(driver.closed,[42])

    def test_failed_mode_query_after_sensor_setup_releases_sensor_before_video_setup(self):
        from test_lip_v4l2 import Driver, STREAMON
        from sranipal_linux.lip_runtime import FacialPackingQueryError
        driver = Driver()

        def capture(candidate, **options):
            return driver.capture(**options)

        with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture', side_effect=capture), patch(
                'sranipal_linux.lip_uvc.FacialStreamControl') as control:
            def fail_query(candidate, fd):
                control.return_value.configure_sensor.assert_called_once_with()
                raise OSError('mode response missing')

            with patch('sranipal_linux.lip_uvc.query_candidate_packing', side_effect=fail_query):
                with self.assertRaisesRegex(FacialPackingQueryError, 'mode response missing'):
                    FacialRuntime.open(self.candidate(), swap_halves='query-uvc', capture_backend='v4l2',
                                       configure_facial_sensor=True, publisher=lambda _: None)

        control.return_value.set_enabled.assert_called_once_with(False, wait_for_reply=True)
        self.assertNotIn(STREAMON, driver.calls)
        control.return_value.release_sensor.assert_called_once_with()
        self.assertEqual(driver.maps, [])
        self.assertEqual(driver.closed, [42])

    def test_failed_uvc_query_closes_capture_and_is_not_retryable_open_error(self):
        from test_lip_v4l2 import Driver,S_FMT
        from sranipal_linux.lip_runtime import FacialPackingQueryError
        d=Driver()
        def capture(candidate,**kwargs):return d.capture(**kwargs)
        with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture',side_effect=capture),patch('sranipal_linux.lip_uvc.query_candidate_packing',side_effect=OSError('uncertain query')):
            with self.assertRaises(FacialPackingQueryError):
                FacialRuntime.open(self.candidate(),swap_halves='query-uvc',capture_backend='v4l2',publisher=lambda _:None)
        self.assertEqual(d.closed,[42]);self.assertNotIn(S_FMT,d.calls)
    def candidate(self):return FacialCameraCandidate('/dev/video1','0bb4:0321','HTC Multimedia Camera',0,'/sys/mock')
    def test_mock_capture_to_native_getter_and_cleanup(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.GetLipData_v2.argtypes=[C.POINTER(LipDataV2)]
        backend=Backend()
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            with FacialRuntime.open(self.candidate(),swap_halves=True,backend=backend) as runtime:
                frame=runtime.step(timestamp_ms=123)
                self.assertEqual((frame.frame,frame.time),(1,123))
                self.assertEqual(runtime.frames_published,1)
                self.assertEqual(native.Initial(3,None),0)
                result=LipDataV2()
                try:
                    self.assertEqual(native.GetLipData_v2(C.byref(result)),0)
                    self.assertEqual((result.frame,result.time),(1,123))
                finally:native.Release(3)
            self.assertTrue(backend.camera.released)

    def test_legacy_capture_to_native_getter(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.GetLipData.argtypes=[C.POINTER(LegacyLipData)]
        backend=Backend()
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            with FacialRuntime.open(self.candidate(),swap_halves=True,backend=backend,version=1) as runtime:
                frame=runtime.step(timestamp_ms=123)
                self.assertEqual(native.Initial(1,None),0)
                result=LegacyLipData();result.image=456
                try:
                    self.assertEqual(native.GetLipData(C.byref(result)),0)
                    self.assertEqual((result.frame,result.time,result.image),(1,123,456))
                    self.assertEqual(list(result.weights),list(frame.weights))
                finally:native.Release(1)
            self.assertTrue(backend.camera.released)
    def test_read_failure_closes_and_stops_publication(self):
        backend=Backend();backend.camera.read=lambda:(False,None)
        published=[]
        runtime=FacialRuntime.open(self.candidate(),swap_halves=False,backend=backend,publisher=published.append)
        with self.assertRaises(RuntimeError):runtime.step(timestamp_ms=1)
        self.assertEqual(runtime.state,FacialRuntimeState.FAILED)
        self.assertEqual(runtime.last_failure_stage,'capture')
        self.assertEqual(published,[]);self.assertTrue(backend.camera.released)
        with self.assertRaises(RuntimeError):runtime.step(timestamp_ms=2)
    def test_isolated_wait_timeouts_preserve_model_history_and_output_sequence(self):
        from sranipal_linux.lip_capture import FacialFrameWaitTimeout
        backend = Backend()
        published = []
        with FacialRuntime.open(self.candidate(), swap_halves=False, backend=backend,
                                publisher=published.append) as runtime:
            first = runtime.step(timestamp_ms=1)
            history = bytes(runtime.tracker.postprocessor.memory)
            with patch.object(runtime.capture, 'read', side_effect=FacialFrameWaitTimeout('no frame')):
                with self.assertRaises(FacialFrameWaitTimeout):
                    runtime.step(timestamp_ms=2)
            self.assertEqual(runtime.state, FacialRuntimeState.RUNNING)
            self.assertEqual(bytes(runtime.tracker.postprocessor.memory), history)
            self.assertEqual(published, [first])
            second = runtime.step(timestamp_ms=3)
            self.assertEqual((second.frame, second.time), (2, 3))
            with patch.object(runtime.capture, 'read', side_effect=FacialFrameWaitTimeout('no frame')):
                for streak in (1,2,3):
                    with self.assertRaises(FacialFrameWaitTimeout):
                        runtime.step(timestamp_ms=4)
                    self.assertEqual(runtime.state, FacialRuntimeState.RUNNING)
                    self.assertEqual(runtime.consecutive_wait_timeouts, streak)
            self.assertEqual(runtime.frame_wait_timeouts, 4)
            self.assertIsNone(runtime.last_failure_stage)
            self.assertFalse(backend.camera.released)
            self.assertEqual(runtime.frames_published, 2)
            self.assertEqual(runtime.step(timestamp_ms=5).frame, 3)
            self.assertEqual(runtime.consecutive_wait_timeouts, 0)
        self.assertTrue(backend.camera.released)

    def test_bad_timestamp_does_not_consume_capture(self):
        backend=Backend();runtime=FacialRuntime.open(self.candidate(),swap_halves=False,backend=backend,publisher=lambda _:None)
        with self.assertRaises(ValueError):runtime.step(timestamp_ms=True)
        self.assertEqual(runtime.capture.sequence,0)
        runtime.close()

    def test_host_timestamp_uses_capture_time_and_wraps_to_signed_int32(self):
        backend=Backend();runtime=FacialRuntime.open(self.candidate(),swap_halves=False,backend=backend,publisher=lambda _:None)
        runtime.capture.clock=lambda:((1<<31)+17)*1_000_000
        frame=runtime.step_host_monotonic()
        self.assertEqual(frame.time,-(1<<31)+17)
        runtime.close()

    def test_dual_mode_publishes_both_sdk_versions_from_one_capture(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.GetLipData.argtypes=[C.POINTER(LegacyLipData)];native.GetLipData_v2.argtypes=[C.POINTER(LipDataV2)]
        backend=Backend()
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            with FacialRuntime.open(self.candidate(),swap_halves=True,backend=backend,version='both') as runtime:
                old,new=runtime.step(timestamp_ms=123)
                self.assertEqual((old.frame,old.time,new.frame,new.time),(1,123,1,123))
                self.assertEqual((native.Initial(1,None),native.Initial(3,None)),(0,0))
                try:
                    v1=LegacyLipData();v2=LipDataV2()
                    self.assertEqual((native.GetLipData(C.byref(v1)),native.GetLipData_v2(C.byref(v2))),(0,0))
                    self.assertEqual(list(v1.weights),list(old.weights));self.assertEqual(list(v2.weights),list(new.weights))
                finally:native.Release(1);native.Release(3)
        self.assertTrue(backend.camera.released)

    def test_dual_preview_reaches_both_caller_owned_buffers(self):
        from sranipal_linux.lip_camera import pack_camera_frame
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.GetLipData.argtypes=[C.POINTER(LegacyLipData)];native.GetLipData_v2.argtypes=[C.POINTER(LipDataV2)]
        backend=Backend();raw=np.arange(320000,dtype=np.uint32).astype(np.uint8).reshape(400,400,2)
        backend.camera.frame=raw
        expected=pack_camera_frame(raw.reshape(400,800),swap_halves=True).tobytes()
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            with FacialRuntime.open(self.candidate(),swap_halves=True,backend=backend,version='both',publish_preview=True) as runtime:
                import cProfile
                from sranipal_linux.rust_model import RustModel
                model=runtime.tracker.model
                evaluator=model.run_image if type(model) is RustModel else model.run
                profile=cProfile.Profile()
                with patch('sranipal_linux.lip_camera.pack_camera_frame', wraps=pack_camera_frame) as pack:
                    profile.runcall(runtime.step,timestamp_ms=123)
                    pack.assert_called_once()
                self.assertEqual(sum(row.callcount for row in profile.getstats()
                    if row.code is evaluator.__func__.__code__),1)
                self.assertEqual((native.Initial(1,None),native.Initial(3,None)),(0,0))
                try:
                    for getter,datatype in ((native.GetLipData,LegacyLipData),(native.GetLipData_v2,LipDataV2)):
                        image=(C.c_ubyte*320008)(*([0xa5]*320008));data=datatype();data.image=C.addressof(image)
                        self.assertEqual(getter(C.byref(data)),0)
                        self.assertEqual(bytes(image[:320000]),expected)
                        self.assertEqual(bytes(image[320000:]),b'\xa5'*8)
                        data.image=None;self.assertEqual(getter(C.byref(data)),0)
                finally:native.Release(1);native.Release(3)
