import unittest
from sranipal_linux.lip_service_cli import parser,run
from sranipal_linux.lip_discovery import FacialCameraCandidate,FacialDiscoveryError

class LipServiceCliTests(unittest.TestCase):
    def test_cli_sets_blas_policy_before_numpy_import_and_preserves_user_settings(self):
        import json
        import os
        import subprocess
        import sys
        script = """
import json, os, sys
from unittest.mock import patch
from sranipal_linux import lip_service_cli
def capture(_):
    assert 'numpy' not in sys.modules
    print(json.dumps({key:os.environ.get(key) for key in policy_keys}))
    return 0
policy_keys = ('OPENBLAS_NUM_THREADS','OPENBLAS_DEFAULT_NUM_THREADS','GOTO_NUM_THREADS','OMP_NUM_THREADS')
with patch.object(os, 'sched_getaffinity', return_value=set(range(int(sys.argv[1])))), patch.object(lip_service_cli, 'run', capture):
    raise SystemExit(lip_service_cli.main(['--packing','native','--version','both','--timestamp','host-monotonic']))
"""
        settings = ('OPENBLAS_NUM_THREADS','OPENBLAS_DEFAULT_NUM_THREADS','GOTO_NUM_THREADS','OMP_NUM_THREADS')
        env = {k:v for k,v in os.environ.items() if k not in settings}
        for cpus, inherited, expected in [(32,{},'4'),(2,{},'2'),(1,{},'1'),
                *((8,{name:'3'},'3' if name=='OPENBLAS_NUM_THREADS' else None) for name in settings)]:
            with self.subTest(cpus=cpus,inherited=inherited):
                child = subprocess.run([sys.executable,'-c',script,str(cpus)], env={**env,**inherited},
                                       capture_output=True, text=True, check=True)
                policy = json.loads(child.stdout)
                self.assertEqual(policy['OPENBLAS_NUM_THREADS'], expected)
                for name, value in inherited.items():
                    self.assertEqual(policy[name],value)

    def args(self):
        return parser().parse_args(['--node','/dev/video4','--packing','swap-halves',
                                   '--version','2','--timestamp','host-monotonic','--duration','1'])
    def candidate(self):return FacialCameraCandidate('/dev/video4','0bb4:0321','HTC Multimedia Camera',0,'/sys/fake')
    def test_explicit_configuration_drives_and_closes_runtime(self):
        calls=[];now=[0.]
        def clock():now[0]+=.3;return now[0]
        class Runtime:
            def step_host_monotonic(self):calls.append('frame')
            def close(self):calls.append('close')
        def factory(candidate,**kwargs):
            calls.append((candidate,kwargs));return Runtime()
        self.assertEqual(run(self.args(),discover=lambda:(self.candidate(),),runtime_factory=factory,clock=clock),0)
        self.assertEqual(calls[0][1],{'swap_halves':True,'assets':None,'version':2,'publish_preview':False})
        self.assertIn('frame',calls);self.assertEqual(calls[-1],'close')
    def test_first_trial_checks_last_publication_on_timeout_and_closes(self):
        from types import SimpleNamespace
        from itertools import count
        from unittest.mock import Mock, patch
        from sranipal_linux.lip_runtime import FacialRuntimeState
        from sranipal_linux.lip_capture import FacialFrameWaitTimeout
        # Import before patching the global clock: read_live_frame captures its
        # default clock at import and is used by later capture/reconnect tests.
        import sranipal_linux.live_readout
        for stamp, expected in ((None,2),(1_499_999_999,2),(1_500_000_000,0)):
            args = self.args()
            args.require_fresh_output = True
            runtime = SimpleNamespace(state=FacialRuntimeState.RUNNING,last_frame_monotonic_ns=stamp,
                                      close=Mock(),step_host_monotonic=Mock(side_effect=FacialFrameWaitTimeout))
            ticks = count()
            with self.subTest(stamp=stamp), patch('time.monotonic_ns', return_value=2_000_000_000):
                self.assertEqual(run(args,discover=lambda:(self.candidate(),),runtime_factory=lambda *a,**k:runtime,
                                     clock=lambda:next(ticks)*.25),expected)
                runtime.close.assert_called_once()

    def test_missing_or_ambiguous_candidate_never_opens_runtime(self):
        called=[]
        for devices in ((),(self.candidate(),self.candidate())):
            with self.assertRaises(FacialDiscoveryError):
                run(self.args(),discover=lambda:devices,runtime_factory=lambda *a,**k:called.append('open'))
        self.assertFalse(called)
    def test_processing_failure_closes_runtime(self):
        calls=[]
        class Runtime:
            def step_host_monotonic(self):raise OSError('camera failure')
            def close(self):calls.append('closed')
        with self.assertRaises(OSError):
            run(self.args(),discover=lambda:(self.candidate(),),runtime_factory=lambda *a,**k:Runtime(),clock=lambda:0)
        self.assertEqual(calls,['closed'])

    def test_both_versions_are_an_explicit_launcher_option(self):
        args=parser().parse_args(['--node','/dev/video4','--packing','native','--version','both','--timestamp','host-monotonic','--duration','1'])
        self.assertEqual(args.version,'both')

    def test_opt_in_diagnostics_are_started_before_capture(self):
        args=self.args();args.diagnostics=True;calls=[];now=[0.]
        def clock():now[0]+=.3;return now[0]
        class Runtime:
            def enable_diagnostics(self):calls.append('diagnostics')
            def step_host_monotonic(self):calls.append('frame')
            def close(self):calls.append('close')
        run(args,discover=lambda:(self.candidate(),),runtime_factory=lambda *a,**k:Runtime(),clock=clock)
        self.assertEqual(calls[0],'diagnostics')
        self.assertIn('frame',calls)
        self.assertEqual(calls[-1],'close')

    def test_direct_capture_options_reach_runtime(self):
        args=self.args();args.capture_backend='v4l2';args.capture_timeout=.4
        calls=[];now=[0.]
        def clock():now[0]+=.6;return now[0]
        class Runtime:
            def step_host_monotonic(self):pass
            def close(self):pass
        def factory(candidate,**options):calls.append(options);return Runtime()
        run(args,discover=lambda:(self.candidate(),),runtime_factory=factory,clock=clock)
        self.assertEqual(calls[0]['capture_backend'],'v4l2')
        self.assertEqual(calls[0]['capture_timeout'],.4)

    def test_driver_timestamp_requires_direct_backend_and_selects_device_clock(self):
        args=self.args();args.timestamp='v4l2-monotonic'
        with self.assertRaises(ValueError):run(args,discover=lambda:self.fail('Unexpected discovery'))
        args.capture_backend='v4l2';calls=[];now=[0.]
        def clock():now[0]+=.3;return now[0]
        class Runtime:
            def step_device_monotonic(self):calls.append('device')
            def close(self):calls.append('close')
        run(args,discover=lambda:(self.candidate(),),runtime_factory=lambda *a,**k:Runtime(),clock=clock)
        self.assertIn('device',calls);self.assertEqual(calls[-1],'close')

    def test_wait_for_selected_camera_before_open_or_announcement(self):
        from dataclasses import replace
        from unittest.mock import Mock, patch
        args = self.args()
        args.node = 'auto'
        args.device_wait = 1.
        original = self.candidate()
        args.camera_id = original.camera_id
        moved = replace(original,node='/dev/video12')
        discoveries = iter(((),(replace(original,usb_serial=b'other'),),(moved,)))
        now = [0.]
        runtime = Mock()
        runtime.step_host_monotonic.side_effect = KeyboardInterrupt
        factory = Mock(return_value=runtime)
        with patch('sranipal_linux.lip_v4l2.probe_capture_node',return_value=True) as probe:
            self.assertEqual(run(args,discover=lambda:next(discoveries),runtime_factory=factory,
                                 clock=lambda:now[0],sleep=lambda dt:now.__setitem__(0,now[0]+dt)),0)
        probe.assert_called_once_with(moved)
        self.assertEqual(factory.call_args.args,(moved,))
        self.assertEqual(now[0],.5)
        runtime.close.assert_called_once()

    def test_wait_for_first_camera_survives_absence_and_uses_remaining_trial_time(self):
        from unittest.mock import Mock
        args = self.args()
        args.wait_for_first_camera, args.device_wait, args.duration = True, .1, 1.
        now = [0.]
        def advance(dt):
            now[0] += dt
        selected = self.candidate()
        def scan():
            return (selected,) if now[0] >= .75 else ()
        runtime = Mock()
        runtime.step_host_monotonic.side_effect = lambda: advance(.25)
        factory = Mock(return_value=runtime)
        self.assertEqual(run(args, discover=scan, runtime_factory=factory, clock=lambda:now[0], sleep=advance), 0)
        self.assertEqual(now[0], 1.)
        self.assertEqual(factory.call_count, 1)
        self.assertEqual(factory.call_args.args, (selected,))
        runtime.step_host_monotonic.assert_called_once()
        runtime.close.assert_called_once()

    def test_wait_for_missing_camera_rejects_missing_model_before_discovery(self):
        import tempfile
        args = self.args()
        args.wait_for_first_camera = True
        with tempfile.TemporaryDirectory() as directory:
            args.assets = directory
            with self.assertRaises(FileNotFoundError):
                run(args, discover=self.fail, sleep=self.fail)

    def test_unavailable_first_camera_obeys_duration_and_interrupt(self):
        args = self.args()
        args.wait_for_first_camera, args.device_wait, args.duration = True, .05, .6
        args.require_fresh_output = True
        now = [0.]
        self.assertEqual(run(args, discover=lambda:(), runtime_factory=self.fail, clock=lambda:now[0],
                             sleep=lambda dt:now.__setitem__(0, now[0]+dt)), 2)
        self.assertEqual(now[0], .6)
        args.duration, args.require_fresh_output = None, False
        def interrupt(_):
            raise KeyboardInterrupt
        self.assertEqual(run(args, discover=lambda:(), runtime_factory=self.fail, sleep=interrupt), 0)

    def test_wait_for_first_camera_only_extends_empty_inventory(self):
        from unittest.mock import patch
        from sranipal_linux.lip_discovery import FacialCameraNotFound, FacialCameraChanged
        args = self.args()
        args.node, args.wait_for_first_camera, args.device_wait, args.duration = 'auto', True, .12, None
        for probe in (False, FacialCameraChanged('identity changed'), PermissionError(13, 'capture denied')):
            with self.subTest(probe=probe):
                now = [0.]
                before = isinstance(probe, PermissionError)
                with patch('sranipal_linux.lip_v4l2.probe_capture_node',
                           side_effect=probe if isinstance(probe, Exception) else None, return_value=probe):
                    with self.assertRaises(PermissionError if before else FacialCameraNotFound):
                        run(args, discover=lambda:(self.candidate(),), runtime_factory=self.fail, clock=lambda:now[0],
                            sleep=lambda dt:now.__setitem__(0, now[0]+dt))
                self.assertEqual(now[0], 0. if before else .12)
        for option, value in (('usb_id', 'wrong'), ('camera_id', 'bad'), ('node', '/wrong')):
            with self.subTest(option=option), patch.object(args, option, value), self.assertRaises(ValueError):
                run(args, discover=self.fail, runtime_factory=self.fail)

    def test_initial_wait_expires_and_ambiguity_is_reported_immediately(self):
        from unittest.mock import patch
        from sranipal_linux.lip_discovery import FacialCameraNotFound
        args = self.args()
        args.device_wait = .35
        args.node = 'auto'
        now = [0.]
        with self.assertRaises(FacialCameraNotFound):
            run(args,discover=lambda:(),runtime_factory=self.fail,clock=lambda:now[0],
                sleep=lambda dt:now.__setitem__(0,now[0]+dt))
        self.assertEqual(now[0],.35)
        with patch('sranipal_linux.lip_v4l2.probe_capture_node',return_value=True), self.assertRaises(FacialDiscoveryError):
            run(args,discover=lambda:(self.candidate(),self.candidate()),runtime_factory=self.fail,
                clock=lambda:0.,sleep=lambda _:self.fail('ambiguous selection retried'))

    def test_reconnect_waits_for_same_interface_and_accepts_new_video_node(self):
        args=self.args();args.duration=5;args.reconnect=True;args.reconnect_interval=1
        from dataclasses import replace
        original=replace(self.candidate(),usb_serial=b'original',video_index=0)
        changed=FacialCameraCandidate('/dev/video9',original.usb_id,original.name,original.priority,original.sysfs_device,0,b'original')
        wrong=FacialCameraCandidate('/dev/video4',original.usb_id,original.name,original.priority,'/sys/different')
        discoveries=iter(((original,), (wrong,), (replace(changed,usb_serial=b'replacement'),),
                          (replace(changed,video_index=1), changed)))
        now=[0.];opened=[];closed=[];published=[]
        class Runtime:
            def __init__(self,index):self.index=index;self.last_failure_stage=None
            def step_host_monotonic(self):
                if self.index==0:
                    self.last_failure_stage='capture';raise OSError('camera disappeared')
                published.append(self.index);now[0]=5
            def close(self):closed.append(self.index)
        def factory(candidate,**kwargs):
            opened.append(candidate.node);return Runtime(len(opened)-1)
        self.assertEqual(run(args,discover=lambda:next(discoveries),runtime_factory=factory,
                             clock=lambda:now[0],sleep=lambda n:now.__setitem__(0,now[0]+n)),0)
        self.assertEqual(opened,['/dev/video4','/dev/video9'])
        self.assertEqual(published,[1]);self.assertEqual(closed,[0,1])

    def test_isolated_wait_timeout_keeps_same_camera_with_reconnect_on_or_off(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from sranipal_linux.lip_runtime import FacialRuntime
        from sranipal_linux.lip_capture import FacialFrameWaitTimeout
        for reconnect in (False, True):
            args = self.args()
            args.reconnect = reconnect
            now = [0.]
            capture = Mock()
            capture.read.side_effect = [FacialFrameWaitTimeout('no buffer'),
                                        SimpleNamespace(sequence=5,host_monotonic_ns=1000000)]
            published = []
            def publish(frame):
                published.append(frame)
                now[0] = 1.
            tracker = Mock()
            runtime = FacialRuntime(capture, tracker, swap_halves=False, publisher=publish)
            factory = Mock(return_value=runtime)
            with self.subTest(reconnect=reconnect):
                self.assertEqual(run(args, discover=lambda:(self.candidate(),), runtime_factory=factory,
                                     clock=lambda:now[0], sleep=lambda _:self.fail('unexpected reconnect')),0)
                factory.assert_called_once()
                capture.close.assert_called_once()
                self.assertEqual(published,[tracker.process_capture.return_value])
                self.assertEqual(runtime.frame_wait_timeouts,1)

    def test_two_wait_timeouts_reopen_only_with_reconnect_enabled(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from sranipal_linux.lip_runtime import FacialRuntime
        from sranipal_linux.lip_capture import FacialFrameWaitTimeout
        for reconnect in (False, True):
            args = self.args()
            args.reconnect = reconnect
            args.reconnect_interval = .01
            now = [0.]
            frames = []
            capture = Mock()
            sample = SimpleNamespace(sequence=8, host_monotonic_ns=1000000)
            capture.read.side_effect = [FacialFrameWaitTimeout(),FacialFrameWaitTimeout(),sample]
            def publish(frame):
                frames.append(frame)
                now[0] = 1.
            def runtime(device):
                return FacialRuntime(device, Mock(), swap_halves=False, publisher=publish)
            first = runtime(capture)
            next_capture = Mock()
            next_capture.read.return_value = sample
            factory = Mock(side_effect=[first,runtime(next_capture)])
            with self.subTest(reconnect=reconnect):
                self.assertEqual(run(args,discover=lambda:(self.candidate(),),runtime_factory=factory,
                                     clock=lambda:now[0], sleep=lambda wait:now.__setitem__(0,now[0]+wait)),0)
                self.assertEqual(len(frames),1)
                self.assertEqual(factory.call_count,2 if reconnect else 1)
                self.assertEqual(capture.read.call_count,2 if reconnect else 3)
                self.assertEqual(next_capture.read.call_count,int(reconnect))
                capture.close.assert_called_once()

    def test_reconnect_does_not_retry_processing_failures(self):
        args=self.args();args.reconnect=True;calls=[]
        class Runtime:
            last_failure_stage='processing'
            def step_host_monotonic(self):raise OSError('model failure')
            def close(self):calls.append('closed')
        with self.assertRaisesRegex(OSError,'model failure'):
            run(args,discover=lambda:(self.candidate(),),runtime_factory=lambda *a,**k:Runtime(),clock=lambda:0,
                sleep=lambda n:self.fail('unexpected retry'))
        self.assertEqual(calls,['closed'])

    def test_reconnect_attempt_limit_and_ambiguous_device_fail_closed(self):
        args=self.args();args.reconnect=True;args.reconnect_attempts=2;calls=[]
        candidate=self.candidate();discoveries=iter(((candidate,),(candidate,candidate),(candidate,candidate)))
        class Runtime:
            last_failure_stage='capture'
            def step_host_monotonic(self):raise OSError('capture failure')
            def close(self):calls.append('closed')
        def factory(*a,**k):calls.append('open');return Runtime()
        from unittest.mock import patch
        with patch('sranipal_linux.lip_v4l2.probe_capture_node',return_value=True), self.assertRaisesRegex(OSError,'capture failure'):
            run(args,discover=lambda:next(discoveries),runtime_factory=factory,clock=lambda:0,sleep=lambda n:None)
        self.assertEqual(calls,['open','closed'])

    def test_disappeared_before_first_open_recovers_only_original_camera(self):
        from dataclasses import replace
        from sranipal_linux.lip_runtime import FacialCameraOpenError
        args = self.args()
        args.reconnect = True
        args.duration = 5
        original = replace(self.candidate(), usb_serial=b'original', video_index=0)
        replacement = replace(original, usb_serial=b'another')
        moved = replace(original, node='/dev/video12')
        discoveries = iter(((original,), (replacement,), (moved,)))
        now = [0.]
        opened, events = [], []
        class Runtime:
            def step_host_monotonic(self):
                events.append('frame')
                now[0] += 1.
            def close(self):
                events.append('close')
        def factory(camera, **kwargs):
            opened.append(camera)
            if camera == original:
                raise FacialCameraOpenError('gone during open') from FileNotFoundError(2, 'unplugged')
            return Runtime()
        run(args, discover=lambda:next(discoveries), runtime_factory=factory,
            clock=lambda:now[0], sleep=lambda dt:now.__setitem__(0,now[0]+dt))
        self.assertEqual(opened, [original, moved])
        self.assertEqual(events, ['frame']*3 + ['close'])

    def test_reconnect_after_node_reuse_at_open_reselects_original_identity(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from sranipal_linux.lip_discovery import FacialCameraChanged
        args = self.args()
        args.reconnect = True
        original = replace(self.candidate(),video_index=0,usb_serial=b'original')
        moved = replace(original,node='/dev/video8')
        discoveries = iter(((original,), (replace(original,usb_serial=b'other'),), (moved,)))
        runtime = Mock()
        runtime.step_host_monotonic.side_effect = KeyboardInterrupt
        factory = Mock(side_effect=(FacialCameraChanged('serial changed'),runtime))
        self.assertEqual(run(args,discover=lambda:next(discoveries),runtime_factory=factory,
                             clock=lambda:0.,sleep=lambda _:None),0)
        self.assertEqual([call.args[0] for call in factory.call_args_list],[original,moved])
        runtime.close.assert_called_once()

    def test_rejected_startup_format_is_not_treated_as_unplug(self):
        from sranipal_linux.lip_runtime import FacialCameraOpenError
        from sranipal_linux.lip_capture import FacialCaptureError
        args = self.args()
        args.reconnect = True
        def factory(camera, **options):
            raise FacialCameraOpenError('setup') from FacialCaptureError('format rejected')
        with self.assertRaises(FacialCameraOpenError):
            run(args, discover=lambda:(self.candidate(),), runtime_factory=factory,
                sleep=lambda _:self.fail('attempted retry'))

    def test_failed_mode_query_during_startup_is_not_replayed(self):
        from sranipal_linux.lip_runtime import FacialPackingQueryError
        args = self.args()
        args.reconnect = True
        args.capture_backend = 'v4l2'
        args.packing = 'query-uvc'
        def factory(camera, **options):
            raise FacialPackingQueryError('transfer outcome unknown')
        with self.assertRaises(FacialPackingQueryError):
            run(args, discover=lambda:(self.candidate(),), runtime_factory=factory,
                sleep=lambda _:self.fail('attempted retry'))

    def test_reconnected_tracker_requeries_packing_and_publishes_new_sdk_previews(self):
        from dataclasses import replace
        import os
        import select
        import tempfile
        from unittest.mock import patch
        from test_lip_v4l2 import Driver
        from sranipal_linux.facial_readiness import announced_facial_camera
        from sranipal_linux.frame_lease import FrameLease, FrameWriterBusy
        from sranipal_linux.live_readout import read_live_frame
        from sranipal_linux.lip_runtime import FacialRuntime
        from sranipal_linux.inference_backend import load_inference_model

        args = self.args()
        args.reconnect = args.configure_facial_sensor = args.preview = True
        args.capture_backend, args.packing, args.version = 'v4l2', 'query-uvc', 'both'
        args.duration, args.reconnect_interval = 3, .1
        original = replace(self.candidate(), usb_serial=b'tracker', video_index=0)
        replacement = replace(original, usb_serial=b'other')
        returned = replace(original, node='/dev/video12')
        discoveries = iter(((original,), (replacement,), (returned,)))
        cameras = []
        drivers = []
        trackers = []
        modes = iter((False,True))
        samples = []
        now = [0.]
        pixels = (bytes([7])*400 + bytes([81])*400)*400
        def factory(candidate, **options):
            driver = Driver(stride=800)
            cameras.append(candidate)
            drivers.append(driver)
            def open_capture(item, **capture_options):
                self.assertEqual(candidate,item)
                capture = driver.capture(**capture_options)
                driver.maps[0].data[:] = pixels
                return capture
            with patch('sranipal_linux.lip_v4l2.FacialV4L2Capture',side_effect=open_capture):
                runtime = FacialRuntime.open(candidate, **options)
                trackers.append(runtime.tracker)
                self.assertTrue(all(announced_facial_camera(root, kind) for kind in (9,10,15)))
                return runtime

        def clock():
            if drivers and len(samples) < len(drivers):
                left = read_live_frame('lip-v1', include_auxiliary=True)
                right = read_live_frame('lip', include_auxiliary=True)
                if left and right:
                    samples.append((left.data.frame,right.data.frame,left.auxiliary,right.auxiliary))
                    if len(samples) == 1:
                        drivers[-1].events = [(42,select.POLLHUP)]
                    else:
                        now[0] = args.duration
            return now[0]

        waits = []
        def unplugged(delay):
            self.assertFalse(any(announced_facial_camera(root, kind) for kind in (9,10,15)))
            for name in ('lip', 'lip-v1'):
                self.assertIsNone(read_live_frame(name))
                with self.assertRaises(FrameWriterBusy):
                    with FrameLease((name,)):
                        pass
            waits.append(delay)
            now[0] += delay

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ,SRANIPAL_LINUX_FRAME_DIR=root), patch(
                'sranipal_linux.lip_uvc.FacialStreamControl') as controls, patch(
                'sranipal_linux.lip_uvc.query_candidate_packing',side_effect=lambda *_: next(modes)) as packing, patch(
                'sranipal_linux.lip_tracker.load_inference_model',wraps=load_inference_model) as model:
            self.assertEqual(run(args,discover=discoveries.__next__,runtime_factory=factory,
                                 clock=clock,sleep=unplugged),0)
            self.assertEqual(waits,[.1,.1])
            for name in ('lip','lip-v1'):
                self.assertIsNone(read_live_frame(name))
            with FrameLease(('lip','lip-v1')):
                pass
            self.assertEqual(packing.call_count,2)
            self.assertEqual(controls.return_value.configure_sensor.call_count,2)
            self.assertEqual(controls.return_value.release_sensor.call_count,2)
            model.assert_called_once()
        self.assertEqual(cameras,[original,returned])
        self.assertIs(trackers[0],trackers[1])
        expected = (bytes([81])*400 + bytes([7])*400)*400
        self.assertEqual(samples,[(1,1,pixels,pixels),(1,1,expected,expected)])
        self.assertEqual([d.closed for d in drivers],[[42],[42]])

    def test_disconnect_during_configured_start_closes_the_camera_without_replaying_writes(self):
        import errno
        from unittest.mock import Mock, patch
        from sranipal_linux.lip_uvc import FacialSensorControlError
        from test_lip_v4l2 import Driver, S_FMT

        for failure in ('sensor','format'):
            driver = Driver()
            args = self.args()
            args.reconnect = args.configure_facial_sensor = True
            args.capture_backend = 'v4l2'
            gone = OSError(errno.ENODEV, 'camera removed')
            control = Mock()
            if failure == 'sensor':
                control.configure_sensor.side_effect = gone
            else:
                driver_ioctl = driver.ioctl
                def ioctl(fd, command, data, mutate):
                    if command == S_FMT:
                        raise gone
                    return driver_ioctl(fd, command, data, mutate)
                driver.ioctl = ioctl
            with self.subTest(failure=failure), patch('sranipal_linux.lip_uvc.FacialStreamControl',return_value=control), patch(
                    'sranipal_linux.lip_v4l2.FacialV4L2Capture',side_effect=lambda candidate,**opts: driver.capture(**opts)), patch(
                    'sranipal_linux.frame_lease.FrameLease'):
                with self.assertRaisesRegex(FacialSensorControlError, 'camera removed'):
                    run(args, discover=lambda: (self.candidate(),), sleep=lambda _: self.fail('replayed setup'))
                control.configure_sensor.assert_called_once()
                control.release_sensor.assert_called_once()
                control.set_enabled.assert_called_once_with(False, wait_for_reply=True)
                self.assertEqual(driver.closed,[42])

    def test_reconnect_retries_camera_open_failure(self):
        from sranipal_linux.lip_runtime import FacialCameraOpenError
        args=self.args();args.duration=5;args.reconnect=True
        now=[0.];opened=[];closed=[]
        class Runtime:
            def __init__(self,index):self.index=index;self.last_failure_stage=None
            def step_host_monotonic(self):
                if self.index==0:
                    self.last_failure_stage='capture';raise TimeoutError('timeout')
                now[0]=5
            def close(self):closed.append(self.index)
        def factory(*a,**k):
            index=len(opened);opened.append(index)
            if index==1:raise FacialCameraOpenError('camera unavailable')
            return Runtime(index)
        run(args,discover=lambda:(self.candidate(),),runtime_factory=factory,
            clock=lambda:now[0],sleep=lambda n:now.__setitem__(0,now[0]+n))
        self.assertEqual(opened,[0,1,2]);self.assertEqual(closed,[0,2])

    def test_runtime_endpoints_follow_facial_reconnect(self):
        import os
        import tempfile
        import socket
        import time
        from contextlib import closing, ExitStack
        from unittest.mock import patch
        from sranipal_linux.lip_runtime import FacialRuntimeState
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_tcp import RuntimeRequestChannel, open_registration
        from sranipal_linux.runtime_protocol import ModuleCommand, RuntimeRequestHeader
        from sranipal_linux.frame_lease import FrameLease
        from sranipal_linux.frames import LipWire,LipWireV1
        import struct

        import shlex
        from dataclasses import replace
        from pathlib import Path

        unit = Path(__file__).resolve().parents[1]/'systemd'/'sranipal-linux-lip.service'
        command = next(line.removeprefix('ExecStart=') for line in unit.read_text().splitlines()
                       if line.startswith('ExecStart='))
        argv = shlex.split(command)
        self.assertEqual(argv[:2], ['/usr/bin/env', 'sranipal-linux-lip-service'])
        args = parser().parse_args(argv[2:])
        self.assertTrue(args.wait_for_first_camera)
        original = replace(self.candidate(), usb_serial=b'test-tracker', video_index=0)
        replacement = replace(original, usb_serial=b'other')
        moved = replace(original, node='/dev/video13')
        discoveries = iter(((original,), (), (replacement,), (moved,)))
        opened = []
        now = [0.]
        starts = []
        start = RuntimeHost.start
        close = RuntimeHost.close
        closes = []
        capture_closes = []
        clients = []
        handles = {}
        announced = []
        resources = ExitStack()
        self.addCleanup(resources.close)
        case = self

        def record(host, *ports):
            addresses = start(host, *ports)
            starts.append(host)
            return addresses

        def close_host(host):
            closes.append(host)
            close(host)

        def read(kind):
            fields=(0,2,3)
            request=RuntimeRequestHeader(55,81,17,handles[kind],len(fields)).encode()
            request+=b''.join(struct.pack('<2xH20x',field) for field in fields)
            transport=clients[0].backend.transport
            transport.send_request(request)
            reply=transport.receive_callback(time.monotonic()+1)
            return struct.unpack_from('<i',reply,2)[0],reply[6+24*len(fields):]

        class Capture:
            state = FacialRuntimeState.RUNNING
            last_failure_stage = 'capture'

            def __init__(self):
                self.output=FrameLease(('lip','lip-v1'))

            def attach_input_publisher(self,publisher):
                self.input_publisher=publisher

            def step_host_monotonic(self):
                host = starts[-1]
                master, alive = host.ports
                if not clients:
                    client=resources.enter_context(open_registration(master,55,'linux'))
                    case.assertEqual(client.connect(), 0)
                    clients.append(client)
                    for kind in (9,10,15):
                        status,handles[kind]=client.create_module(kind)
                        case.assertEqual(status,0)
                        case.assertEqual(client.module_command(ModuleCommand.INITIALIZE,handles[kind]),0)
                        case.assertEqual(client.module_command(ModuleCommand.START,handles[kind]),0)
                    for kind in (10,15):
                        case.assertEqual(client.link_modules(handles[9],handles[kind]),0)
                    announced.append(Path(directory.name,'lip.ports').read_bytes())
                case.assertEqual(host.context_count,1)
                case.assertIs(host.service,self)
                with closing(RuntimeRequestChannel(alive, 1)) as channel:
                    channel.send_request(b'Are you alive?')
                    case.assertEqual(channel.receive_callback(time.monotonic() + 1), bytes(1))
                recovered=len(opened)>1
                if recovered:
                    for kind in (10,15):case.assertEqual(read(kind),(13,b''))
                for wire in (LipWireV1,LipWire):
                    frame=wire()
                    frame.frame=1 if recovered else 70
                    frame.time=8 if recovered else 560
                    frame.weights[0]=.75 if recovered else .25
                    self.output(frame)
                self.input_publisher(bytes(320000),(.9,)*30,
                                     timestamp_ms=frame.time,published_ns=time.monotonic_ns())
                for kind,size in ((10,27),(15,60)):
                    status,payload=read(kind)
                    case.assertEqual(status,0)
                    case.assertEqual(struct.unpack_from('<f',payload)[0],.75 if recovered else .25)
                    case.assertEqual(struct.unpack_from('<ii',payload,size*4),
                                     (1,8) if recovered else (70,560))
                if not recovered:
                    self.state = FacialRuntimeState.FAILED
                    raise OSError('simulated camera disconnect')
                case.assertEqual(Path(directory.name,'lip.ports').read_bytes(),announced[0])
                case.assertEqual(clients[0].disconnect(),0)
                raise KeyboardInterrupt  # Stop the long-running service after recovery.

            def close(self):
                capture_closes.append(self)
                if self.state==FacialRuntimeState.FAILED:
                    case.assertIsNotNone(starts[-1].ports)
                else:
                    case.assertIsNone(starts[-1].ports)
                self.output.close()
                self.state = FacialRuntimeState.CLOSED

        def retry_wait(seconds):
            self.assertIsNotNone(starts[0].ports)
            self.assertEqual(starts[0].context_count,1)
            self.assertEqual(Path(directory.name,'lip.ports').read_bytes(),announced[0])
            for kind in (10,15):
                self.assertEqual(clients[0].get_module_info(handles[kind])[1].record[4],3)
                self.assertEqual(read(kind),(13,b''))
            now[0] += seconds

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        def open_camera(candidate, **options):
            opened.append(candidate)
            self.assertEqual(options['capture_backend'], 'v4l2')
            self.assertEqual(options['version'], 'both')
            self.assertTrue(options['enable_facial_stream'])
            self.assertTrue(options['configure_facial_sensor'])
            self.assertEqual(options['swap_halves'], 'query-uvc')
            self.assertTrue(options['publish_preview'])
            return Capture()

        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory.name), patch.object(
                RuntimeHost, 'start', record), patch.object(RuntimeHost,'close',close_host), patch(
                'sranipal_linux.lip_v4l2.probe_capture_node', return_value=True):
            self.assertEqual(run(args, discover=discoveries.__next__, runtime_factory=open_camera,
                                 clock=lambda: now[0], sleep=retry_wait), 0)
        self.assertEqual(opened, [original, moved])
        self.assertEqual(len(starts), 1)
        self.assertEqual(closes,starts)
        self.assertEqual(len(capture_closes),2)
        self.assertIsNot(capture_closes[0],capture_closes[1])
        self.assertTrue(all(host.ports is None for host in starts))

    def test_hosted_versions_return_camera_images_and_reject_unavailable_modules(self):
        import ctypes as C
        import os
        import tempfile
        from contextlib import ExitStack
        from unittest.mock import patch
        import numpy as np
        from sranipal_linux.frames import LipDataV2
        from sranipal_linux.lip_camera import pack_camera_frame
        from sranipal_linux.lip_runtime import FacialRuntime
        from test_bridge import LegacyLipData
        from test_lip_capture import Backend

        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        native = C.CDLL(library)
        native.Initial.argtypes = [C.c_int32, C.c_void_p]
        native.GetLipData.argtypes = [C.POINTER(LegacyLipData)]
        native.GetLipData_v2.argtypes = [C.POINTER(LipDataV2)]
        backend = Backend()
        raw = np.arange(320000, dtype=np.uint32).astype(np.uint8).reshape(400, 400, 2)
        backend.camera.frame = raw
        expected = pack_camera_frame(raw.reshape(400, 800), swap_halves=True).tobytes()
        capture = FacialRuntime.step_host_monotonic
        getters = {1: (native.GetLipData, LegacyLipData), 3: (native.GetLipData_v2, LipDataV2)}

        for version, supported in ((1, (1,)), (2, (3,)), ('both', (1, 3))):
            with self.subTest(version=version), ExitStack() as cleanup:
                directory = cleanup.enter_context(tempfile.TemporaryDirectory())
                cleanup.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory))
                now = [0.]
                os.environ.pop('SRANIPAL_LINUX_MASTER_PORT', None)

                def read_frame(runtime):
                    with ExitStack() as client:
                        client.callback(native.SRanipalLinux_DestroyRuntimeConnection)
                        # A failed SDK Initial can destroy the shared camera.
                        # Check unsupported versions before creating the stream
                        # whose actual processing/output this test observes.
                        for module in getters.keys() - set(supported):
                            self.assertEqual(native.Initial(module, None), 1)
                        for module in supported:
                            self.assertEqual(native.Initial(module, None), 0)
                            client.callback(native.Release, module)
                        capture(runtime)
                        for module in supported:
                            getter, frame_type = getters[module]
                            image = (C.c_ubyte * 320000)()
                            frame = frame_type()
                            frame.image = C.addressof(image)
                            self.assertEqual(getter(C.byref(frame)), 0)
                            self.assertEqual(frame.frame, 1)
                            self.assertEqual(bytes(image), expected)
                    now[0] = 1.

                def factory(candidate, **options):
                    return FacialRuntime.open(candidate, backend=backend, **options)

                cleanup.enter_context(patch.object(FacialRuntime, 'step_host_monotonic', read_frame))
                args = self.args()
                args.version = version
                args.runtime_ports = [0, 0]
                self.assertEqual(run(args, discover=lambda: (self.candidate(),),
                                     runtime_factory=factory, clock=lambda: now[0]), 0)

    def test_opencv_read_exception_reconnects_and_publishes_on_renumbered_node(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from sranipal_linux.lip_runtime import FacialRuntime
        from test_lip_capture import Backend
        args = self.args()
        args.duration = 5
        args.reconnect = True
        original = self.candidate()
        moved = replace(original, node='/dev/video11')
        discoveries = iter(((original,), (moved,)))
        first, second = Backend(), Backend()
        first.error = type('OpenCVError', (Exception,), {})
        first.camera.read = Mock(side_effect=first.error('device removed'))
        backends = iter((first, second))
        opened = []
        frames = []
        now = [0.]

        def publish(frame):
            frames.append(frame)
            now[0] = 5

        def open_runtime(candidate, **options):
            opened.append(candidate.node)
            return FacialRuntime.open(candidate, backend=next(backends), publisher=publish, **options)

        self.assertEqual(run(args, discover=discoveries.__next__, runtime_factory=open_runtime,
                             clock=lambda: now[0], sleep=lambda dt: now.__setitem__(0, now[0]+dt)), 0)
        self.assertEqual(opened, [original.node, moved.node])
        self.assertEqual([frame.frame for frame in frames], [1])
        self.assertTrue(first.camera.released and second.camera.released)

    def test_reconnect_surfaces_revoked_camera_permission(self):
        from sranipal_linux.lip_runtime import FacialCameraOpenError
        from unittest.mock import Mock
        args = self.args()
        args.reconnect = True
        runtime = Mock(last_failure_stage='capture')
        runtime.step_host_monotonic.side_effect = OSError('unplug')
        def open_camera(*args, **kwargs):
            if runtime.close.called:
                raise FacialCameraOpenError('open failed') from PermissionError('access denied')
            return runtime
        discover = iter(((self.candidate(),), (self.candidate(),)))
        with self.assertRaisesRegex(PermissionError, '/dev/video4.*access denied'):
            run(args, discover=discover.__next__, runtime_factory=open_camera,
                clock=lambda: 0., sleep=lambda _: None)
