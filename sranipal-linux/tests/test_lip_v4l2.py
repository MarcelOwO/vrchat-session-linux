import errno
import select
import unittest
from unittest.mock import patch
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux.lip_capture import FacialCaptureError, FacialFrameWaitTimeout
from sranipal_linux.lip_v4l2 import FacialV4L2Capture,QUERYCAP,S_FMT,REQBUFS,QUERYBUF,QBUF,DQBUF,STREAMON,STREAMOFF

class Mapping:
    def __init__(self,size):self.data=bytearray(size);self.closed=False
    def __len__(self):return len(self.data)
    def __getitem__(self,key):return self.data[key]
    def close(self):self.closed=True

class Driver:
    def __init__(self,stride=804):
        self.stride=stride;self.calls=[];self.maps=[];self.closed=[];self.events=[(42,select.POLLIN)];self.invalid_format=False;self.corrupt=False;self.invalid_index=False
    def open(self,path,flags):return 42
    def close(self,fd):self.closed.append(fd)
    def ioctl(self,fd,cmd,arg,mutate):
        self.calls.append(cmd)
        if cmd==QUERYCAP:arg.capabilities=0x04000001
        elif cmd==S_FMT:
            arg.fmt.pix.bytesperline=self.stride;arg.fmt.pix.sizeimage=self.stride*400
            if self.invalid_format:arg.fmt.pix.width=399
        elif cmd==REQBUFS:arg.count=2
        elif cmd==QUERYBUF:arg.length=self.stride*400;arg.m.offset=arg.index*arg.length
        elif cmd==DQBUF:
            arg.index=2 if self.invalid_index else 0;arg.bytesused=self.stride*400;arg.field=1
            if self.corrupt:arg.flags=0x40
    def map(self,fd,size,**kwargs):
        m=Mapping(size);self.maps.append(m);return m
    def poller(self):return Poller(self)
    def capture(self,**kwargs):
        with patch('sranipal_linux.lip_v4l2.verify_open_camera') as verify:
            verify.side_effect=getattr(self,'identity_error',None)
            return FacialV4L2Capture(FacialCameraCandidate('/dev/video0','0bb4:0321','test',0,'/sys/test'),
                opener=self.open,closer=self.close,ioctl=self.ioctl,mapper=self.map,poller=self.poller,**kwargs)

class Poller:
    def __init__(self,driver):self.driver=driver
    def register(self,*args):pass
    def poll(self,ms):
        return self.driver.events if ms else getattr(self.driver, 'queued_events', [])

class V4L2Tests(unittest.TestCase):
    def test_markerless_configured_switch_uses_video_delivery_and_preserves_release_order(self):
        from sranipal_linux.lip_property_call import property_header
        from sranipal_linux.lip_uvc import query_candidate_packing
        driver = Driver(stride=800)
        candidate = FacialCameraCandidate('/dev/video0','0bb4:0321','test',0,'/sys/test')
        reports = []
        def response(header, data):
            if header == property_header('set',0):
                reports.append(data)
                return 0, data
            self.assertEqual(header,property_header('get',0))
            incoming = bytearray(64)
            if reports[-1][:2] != b'\x50\x14':
                incoming[0] = 0x56
                if reports[-1][0] == 0x51:
                    incoming[17] = 1
            return 0, bytes(incoming)

        with patch('sranipal_linux.lip_uvc._candidate_operation') as resolve, patch('sranipal_linux.lip_uvc.time.sleep'):
            operation = resolve.return_value
            operation.negotiate.return_value = 64
            operation.side_effect = response
            with driver.capture(configure_facial_sensor=True,
                                packing_query=lambda fd:query_candidate_packing(candidate,fd)) as capture:
                self.assertTrue(capture.detected_swap_halves)
                self.assertEqual(capture.stream_start_exchange,
                                 dict(completion_marker_seen=False,last_marker=0,write_calls=1,read_calls=12))
                self.assertEqual(len(capture.read().pixels),320000)
                self.assertEqual(len(reports),13)  # 11 setup registers, packing read, start.
            self.assertEqual([r[:4] for r in reports[-4:]], [
                b'\x50\x14\x00\x01', b'\x50\x14\x00\x00', b'\x50\xab\x60\x01', b'\x50\x14\x00\x00'])
            self.assertEqual(driver.calls.count(STREAMOFF),1)
            self.assertEqual(driver.closed,[42])

    def test_backlogged_frames_send_only_the_latest_complete_image_to_both_sdk_versions(self):
        from sranipal_linux.lip_runtime import FacialRuntime
        candidate = FacialCameraCandidate('/dev/video0', '0bb4:0321', 'test', 0, '/sys/test')
        for newest_flags, newest_size, selected in ((0, 320000, 1), (0x40, 320000, 0), (0, 319999, 0)):
            with self.subTest(newest_flags=newest_flags, newest_size=newest_size):
                driver = Driver(stride=800)
                driver.queued_events = [(42, select.POLLIN)]
                original = driver.ioctl
                sequence = iter(((0, 41, 80000, 0, 320000), (1, 43, 96000, newest_flags, newest_size)))
                returned = []
                def ioctl(fd, cmd, arg, mutate):
                    original(fd, cmd, arg, mutate)
                    if cmd == DQBUF:
                        arg.index, arg.sequence, arg.timestamp.usec, flags, arg.bytesused = next(sequence)
                        arg.timestamp.sec = 1
                        arg.flags = 0x2000 | flags
                    elif cmd == QBUF and STREAMON in driver.calls:
                        returned.append(arg.index)
                        # The driver may overwrite a requeued mapping immediately.
                        driver.maps[arg.index].data[:] = bytes(320000)
                driver.ioctl = ioctl
                previews = []
                def publish(frame, *, preview):
                    previews.append((frame.frame, frame.time, preview))
                def capture(candidate, **options):
                    return driver.capture(clock_ns=lambda: 1_100_000_000, **options)
                with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture', side_effect=capture):
                    with FacialRuntime.open(candidate, swap_halves=False, capture_backend='v4l2',
                                            version='both', publisher=publish, publish_preview=True) as runtime:
                        images = [bytes([31])*320000, bytes([89])*320000]
                        for mapping, image in zip(driver.maps, images):
                            mapping.data[:] = image
                        with patch.object(runtime.tracker, 'predict_image', wraps=runtime.tracker.predict_image) as predict:
                            runtime.step_device_monotonic()
                        predict.assert_called_once()
                        self.assertEqual(predict.call_args.args[0].tobytes(), images[selected])
                        timestamp = (1080, 1096)[selected]
                        self.assertEqual(previews, [(1, timestamp, images[selected])]*2)
                        self.assertEqual(sorted(returned), [0, 1])
                        self.assertEqual(runtime.capture.superseded_frames, selected)
                        self.assertEqual(runtime.capture.damaged_frames, int(bool(newest_flags)))
                        self.assertEqual(runtime.capture.short_frames, int(newest_size < 320000))
                        self.assertEqual(runtime.capture.missing_driver_frames, 1)
                        self.assertEqual(runtime.capture.driver_frame_age_ms, 1100 - timestamp)

    def test_drain_race_keeps_complete_frame_and_disconnect_releases_held_buffer(self):
        for failure in (errno.EAGAIN, errno.EINTR, errno.ENODEV):
            with self.subTest(failure=failure):
                driver = Driver()
                driver.queued_events = [(42, select.POLLIN)]
                original = driver.ioctl
                def ioctl(fd, cmd, arg, mutate):
                    original(fd, cmd, arg, mutate)
                    if cmd == DQBUF and driver.calls.count(DQBUF) == 2:
                        raise OSError(failure, 'second dequeue')
                driver.ioctl = ioctl
                with driver.capture() as capture:
                    if failure == errno.ENODEV:
                        with self.assertRaises(OSError):
                            capture.read()
                        self.assertEqual(capture.sequence, 0)
                    else:
                        self.assertEqual(capture.read().sequence, 0)
                        self.assertIsNone(capture.driver_frame_age_ms)
                    self.assertEqual(driver.calls.count(QBUF), 3)
                    self.assertEqual(capture.superseded_frames, 0)

    def test_reassigned_node_closes_before_any_ioctl(self):
        driver=Driver()
        driver.identity_error=ValueError('Opened video interface changed since discovery')
        with self.assertRaisesRegex(ValueError,'interface changed'):
            driver.capture()
        self.assertEqual(driver.closed,[42])
        self.assertEqual(driver.calls,[])

    def test_probe_rejects_reassigned_node_before_querying_format(self):
        from sranipal_linux.lip_v4l2 import probe_capture_node
        candidate = FacialCameraCandidate('/dev/video0','0bb4:0321','camera',0,'/sys/original')
        with patch('sranipal_linux.lip_v4l2.os.open', return_value=42), patch(
                'sranipal_linux.lip_v4l2.verify_open_camera', side_effect=ValueError('changed')
        ) as verify, patch('sranipal_linux.lip_v4l2.fcntl.ioctl') as ioctl, patch(
                'sranipal_linux.lip_v4l2.os.close') as close:
            with self.assertRaisesRegex(ValueError, 'changed'):
                probe_capture_node(candidate)
            verify.assert_called_once_with(candidate, 42)
            ioctl.assert_not_called()
            close.assert_called_once_with(42)

    def test_driver_interval_is_queried_without_setting_rate(self):
        from sranipal_linux.lip_v4l2 import G_PARM
        driver=Driver()
        original=driver.ioctl
        def query(fd,cmd,arg,mutate):
            if cmd==G_PARM:
                self.assertEqual(arg.type,1)
                arg.parm.capture.numerator=1001
                arg.parm.capture.denominator=60000
            else:original(fd,cmd,arg,mutate)
        driver.ioctl=query
        with driver.capture() as camera:
            self.assertAlmostEqual(camera.reported_fps(),60000/1001)
            camera._ioctl=original
            self.assertIsNone(camera.reported_fps())

    def test_vendor_stream_switch_is_paired_with_shutdown_and_failed_start(self):
        for failed_start in (False,True):
            driver = Driver()
            original = driver.ioctl
            def ioctl(fd,cmd,arg,mutate):
                if cmd==STREAMON and failed_start:
                    raise OSError('STREAMON failed')
                original(fd,cmd,arg,mutate)
            driver.ioctl = ioctl
            with patch('sranipal_linux.lip_uvc.FacialStreamControl') as prepare:
                if failed_start:
                    with self.assertRaises(OSError):
                        driver.capture(enable_facial_stream=True)
                else:
                    with driver.capture(enable_facial_stream=True):
                        prepare.return_value.set_enabled.assert_called_once_with(True)
                self.assertEqual([c.args for c in prepare.return_value.set_enabled.call_args_list], [(True,), (False,)])
                self.assertEqual(driver.closed, [42])

    def test_configured_release_finishes_all_cleanup_after_a_missing_reply(self):
        from unittest.mock import call
        from sranipal_linux.lip_uvc import FacialSensorControlError

        for fail in ('stop','release'):
            driver = Driver()
            with self.subTest(fail=fail), patch('sranipal_linux.lip_uvc.FacialStreamControl') as factory:
                control = factory.return_value
                capture = driver.capture(configure_facial_sensor=True)
                control.reset_mock()
                error = FacialSensorControlError('missing reply')
                if fail == 'stop':
                    control.set_enabled.side_effect = (error,None)
                else:
                    control.release_sensor.side_effect = error
                with self.assertRaisesRegex(FacialSensorControlError, 'missing reply'):
                    capture.close()
                capture.close()
                self.assertEqual(control.mock_calls, [
                    call.set_enabled(False, wait_for_reply=True),call.release_sensor(),
                    call.set_enabled(False, wait_for_reply=True)
                ])
                self.assertEqual(driver.calls.count(STREAMOFF),1)
                self.assertEqual(driver.closed,[42])
                self.assertTrue(all(buffer.closed for buffer in driver.maps))

    def test_padded_yuyv_frame_is_copied_and_requeued(self):
        d=Driver();capture=d.capture(clock_ns=lambda:123)
        for row in range(400):d.maps[0].data[row*804:row*804+800]=bytes([row%256])*800
        frame=capture.read();self.assertEqual((frame.sequence,frame.host_monotonic_ns),(0,123))
        self.assertEqual(frame.pixels[:800],bytes(800))
        self.assertEqual(frame.pixels[800:1600],bytes([1])*800)
        self.assertEqual(len(frame.pixels),320000)
        self.assertEqual(d.calls.count(QBUF),3)
        capture.close();self.assertEqual(d.calls[-1],STREAMOFF)
        self.assertEqual(d.closed,[42]);self.assertTrue(all(x.closed for x in d.maps))
        self.assertEqual(frame.pixels[800],1)
    def test_timeout_and_device_poll_failure(self):
        d=Driver();now=[0.]
        def clock():now[0]+=.3;return now[0]
        capture=d.capture(clock=clock,timeout=1)
        d.events=[]
        with self.assertRaises(FacialFrameWaitTimeout):capture.read()
        d.events=[(42,select.POLLHUP)]
        with self.assertRaises(FacialCaptureError):capture.read()
        capture.close()
    def test_damaged_buffer_is_requeued_before_the_next_frame(self):
        d=Driver();original=d.ioctl
        def ioctl(fd,cmd,arg,mutate):
            original(fd,cmd,arg,mutate)
            if cmd==DQBUF:
                arg.sequence=d.calls.count(DQBUF)
                arg.index=arg.sequence-1
                if arg.sequence==1:arg.flags=0x40
        d.ioctl=ioctl
        with d.capture() as capture:
            d.maps[1].data[0]=123
            frame=capture.read()
            self.assertEqual((frame.pixels[0],frame.sequence,frame.device_sequence),(123,0,2))
            self.assertEqual((capture.damaged_frames,d.calls.count(QBUF)),(1,4))

    def test_sequence_gaps_include_wrap_and_exclude_returned_damaged_buffers(self):
        driver = Driver()
        original = driver.ioctl
        buffers = iter(((0xfffffffe,0), (0xffffffff,0x40), (0,0), (3,0), (3,0), (1,0)))
        def ioctl(fd, cmd, arg, mutate):
            original(fd, cmd, arg, mutate)
            if cmd == DQBUF:
                arg.sequence, arg.flags = next(buffers)
        driver.ioctl = ioctl
        with driver.capture() as capture:
            frames = [capture.read() for _ in range(5)]
            self.assertEqual([f.sequence for f in frames], list(range(5)))
            self.assertEqual(capture.missing_driver_frames, 2)
            self.assertEqual(capture.damaged_frames, 1)
            self.assertEqual(capture.driver_sequence_discontinuities, 2)

    def test_continuous_damage_expires_original_deadline(self):
        d=Driver();d.corrupt=True
        ticks=iter((0.,.1,.3,1.))
        with d.capture(clock=lambda:next(ticks),timeout=1.) as capture:
            with self.assertRaises(FacialFrameWaitTimeout):capture.read()
            self.assertEqual((capture.damaged_frames,capture.sequence,d.calls.count(QBUF)),(2,0,4))

    def test_invalid_index_is_rejected_without_requeue(self):
        d=Driver();d.invalid_index=True
        with d.capture() as capture:
            with self.assertRaises(FacialCaptureError):capture.read()
            self.assertEqual(d.calls.count(QBUF),2)

    def test_failed_negotiation_closes_fd(self):
        d=Driver();d.invalid_format=True
        with self.assertRaises(FacialCaptureError):d.capture()
        self.assertEqual(d.closed,[42]);self.assertNotIn(STREAMON,d.calls)
    def test_nonprogressive_format_is_rejected_before_streaming(self):
        d=Driver();original=d.ioctl
        def ioctl(fd,cmd,arg,mutate):
            original(fd,cmd,arg,mutate)
            if cmd==S_FMT:arg.fmt.pix.field=4
        d.ioctl=ioctl
        with self.assertRaisesRegex(FacialCaptureError,'progressive'):d.capture()
        self.assertEqual(d.closed,[42]);self.assertNotIn(REQBUFS,d.calls)
    def test_nonprogressive_frame_is_requeued_and_rejected(self):
        d=Driver();original=d.ioctl
        def ioctl(fd,cmd,arg,mutate):
            original(fd,cmd,arg,mutate)
            if cmd==DQBUF:arg.field=2
        d.ioctl=ioctl
        with d.capture() as capture:
            with self.assertRaisesRegex(FacialCaptureError,'non-progressive'):capture.read()
            self.assertEqual(d.calls.count(QBUF),3)
    def test_eagain_is_retried(self):
        d=Driver();original=d.ioctl;count=[0]
        def ioctl(fd,cmd,arg,mutate):
            if cmd==DQBUF and count[0]==0:
                count[0]+=1;raise OSError(errno.EAGAIN,'retry')
            return original(fd,cmd,arg,mutate)
        d.ioctl=ioctl
        with d.capture() as capture:self.assertEqual(len(capture.read().pixels),320000)
        self.assertEqual(count,[1])

    def test_v4l2_timestamp_and_device_sequence_are_retained(self):
        d=Driver();original=d.ioctl
        def ioctl(fd,cmd,arg,mutate):
            original(fd,cmd,arg,mutate)
            if cmd==DQBUF:
                arg.flags=0x2000|0x10000;arg.timestamp.sec=42;arg.timestamp.usec=123456;arg.sequence=93
        d.ioctl=ioctl
        with d.capture(clock_ns=lambda:999) as capture:
            frame=capture.read()
            self.assertEqual((frame.sequence,frame.host_monotonic_ns),(0,999))
            self.assertEqual((frame.device_sequence,frame.device_monotonic_ns,frame.timestamp_source),
                             (93,42123456000,'start-of-exposure'))

    def test_invalid_v4l2_monotonic_timestamp_is_requeued(self):
        d=Driver();original=d.ioctl
        def ioctl(fd,cmd,arg,mutate):
            original(fd,cmd,arg,mutate)
            if cmd==DQBUF:arg.flags=0x2000;arg.timestamp.usec=1000000
        d.ioctl=ioctl
        with d.capture() as capture:
            with self.assertRaises(FacialCaptureError):capture.read()
            self.assertEqual(d.calls.count(QBUF),3)

    def test_explicit_device_timestamp_reaches_sdk_frame(self):
        from sranipal_linux.lip_runtime import FacialRuntime
        d=Driver();original=d.ioctl;published=[]
        def ioctl(fd,cmd,arg,mutate):
            original(fd,cmd,arg,mutate)
            if cmd==DQBUF:arg.flags=0x2000;arg.timestamp.sec=42;arg.timestamp.usec=987654
        d.ioctl=ioctl
        candidate=FacialCameraCandidate('/dev/video0','0bb4:0321','test',0,'/sys/test')
        with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture',side_effect=lambda *a,**k:d.capture(clock_ns=lambda:123)):
            with FacialRuntime.open(candidate,swap_halves=False,capture_backend='v4l2',publisher=published.append) as runtime:
                frame=runtime.step_device_monotonic()
                self.assertEqual(frame.time,42987);self.assertEqual(len(published),1)

    def test_missing_driver_monotonic_timestamp_does_not_use_host_clock(self):
        from sranipal_linux.lip_runtime import FacialRuntime,FacialRuntimeState
        d=Driver();candidate=FacialCameraCandidate('/dev/video0','0bb4:0321','test',0,'/sys/test')
        with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture',side_effect=lambda *a,**k:d.capture(clock_ns=lambda:123)):
            runtime=FacialRuntime.open(candidate,swap_halves=False,capture_backend='v4l2',publisher=lambda _:self.fail('Published'))
            with self.assertRaisesRegex(ValueError,'No valid driver monotonic timestamp'):runtime.step_device_monotonic()
            self.assertEqual(runtime.state,FacialRuntimeState.FAILED)

    def test_direct_capture_reaches_facial_inference_and_publication(self):
        from sranipal_linux.lip_runtime import FacialRuntime
        d=Driver();published=[]
        candidate=FacialCameraCandidate('/dev/video0','0bb4:0321','test',0,'/sys/test')
        with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture',side_effect=lambda *a,**k:d.capture(clock_ns=lambda:123000000)):
            with FacialRuntime.open(candidate,swap_halves=False,capture_backend='v4l2',publisher=published.append) as runtime:
                frame=runtime.step_host_monotonic()
                self.assertEqual((frame.frame,frame.time),(1,123))
                self.assertEqual(len(published),1)
        self.assertEqual(d.closed,[42])

    def test_sdk_frame_expires_then_resumes_on_the_same_capture_stream(self):
        import ctypes
        import os
        import tempfile
        import time
        from sranipal_linux.frames import LipDataV2
        from sranipal_linux.lip_runtime import FacialRuntime
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        native = ctypes.CDLL(library)
        driver = Driver(stride=800)
        candidate = FacialCameraCandidate('/dev/video0','0bb4:0321','test',0,'/sys/test')
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,SRANIPAL_LINUX_FRAME_DIR=directory), patch(
            'sranipal_linux.lip_v4l2.FacialV4L2Capture', side_effect=lambda *a,**k:driver.capture()
        ):
            with FacialRuntime.open(candidate,swap_halves=False,capture_backend='v4l2') as runtime:
                runtime.step(timestamp_ms=10)
                self.assertEqual(native.Initial(3,None),0)
                self.addCleanup(native.Release,3)
                sdk = LipDataV2()
                self.assertEqual(native.GetLipData_v2(ctypes.byref(sdk)),0)
                self.assertEqual((sdk.frame,sdk.time),(1,10))
                # Age the next publication so the real SDK freshness check is deterministic.
                with patch('sranipal_linux.frames.time.monotonic_ns',return_value=time.monotonic_ns()-600_000_000):
                    runtime.step(timestamp_ms=20)
                driver.events = []
                clock = iter((0.,1.1,2.,3.1))
                runtime.capture.clock = clock.__next__
                for _ in range(2):
                    with self.assertRaises(FacialFrameWaitTimeout):
                        runtime.step(timestamp_ms=30)
                    self.assertEqual(native.GetLipData_v2(ctypes.byref(sdk)),13)
                    self.assertEqual((sdk.frame,sdk.time),(1,10))
                driver.events = [(42,select.POLLIN)]
                runtime.capture.clock = lambda:4.
                runtime.step(timestamp_ms=40)
                self.assertEqual(native.GetLipData_v2(ctypes.byref(sdk)),0)
                self.assertEqual((sdk.frame,sdk.time),(3,40))
                self.assertEqual(driver.calls.count(STREAMON),1)
                self.assertNotIn(STREAMOFF,driver.calls)
            self.assertEqual(driver.calls.count(STREAMOFF),1)

    def test_short_frame_is_skipped_before_sdk_preview_and_inference(self):
        from sranipal_linux.lip_runtime import FacialRuntime
        driver = Driver(stride=804)
        required = 804*399 + 800
        buffers = iter(((0, required-1), (1, required)))
        original = driver.ioctl
        def ioctl(fd, cmd, arg, mutate):
            original(fd, cmd, arg, mutate)
            if cmd == DQBUF:
                arg.index, arg.bytesused = next(buffers)
                arg.sequence = 17 + arg.index
        driver.ioctl = ioctl
        candidate = FacialCameraCandidate('/dev/video0','0bb4:0321','test',0,'/sys/test')
        previews = []
        def publish(frame, *, preview):
            previews.append((frame.frame, preview))
        with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture', side_effect=lambda *a, **kw:driver.capture()):
            with FacialRuntime.open(candidate, swap_halves=False, capture_backend='v4l2',
                                    version='both', publisher=publish, publish_preview=True) as runtime:
                driver.maps[0].data[:] = b'X' * (804*400)
                driver.maps[1].data[:] = b'Y' * (804*400)
                runtime.step_host_monotonic()
                self.assertEqual(previews, [(1, b'Y'*320000)]*2)
                self.assertEqual(runtime.frames_published, 1)
                self.assertEqual(runtime.capture.short_frames, 1)
                self.assertEqual(runtime.capture.missing_driver_frames, 0)
                self.assertEqual(driver.calls.count(QBUF), 4)

    def test_stream_of_empty_frames_times_out_and_oversized_buffer_fails(self):
        driver = Driver()
        original = driver.ioctl
        size = 0
        def ioctl(fd, cmd, arg, mutate):
            original(fd, cmd, arg, mutate)
            if cmd == DQBUF:
                arg.bytesused = size
        driver.ioctl = ioctl
        ticks = iter((0., .2, .6, 1.))
        with driver.capture(clock=ticks.__next__, timeout=1.) as capture:
            with self.assertRaises(FacialFrameWaitTimeout):
                capture.read()
            self.assertEqual((capture.short_frames, capture.sequence), (2, 0))
            size = len(driver.maps[0]) + 1
            capture.clock = lambda: 2.
            with self.assertRaisesRegex(FacialCaptureError, 'exceeds the mapped buffer'):
                capture.read()
            self.assertEqual((capture.short_frames, driver.calls.count(QBUF)), (2, 5))
