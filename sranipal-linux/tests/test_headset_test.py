import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from sranipal_linux.eye_discovery import EyeUsbCandidate, EyeHidCandidate
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux import eye_service_cli, lip_service_cli

spec = importlib.util.spec_from_file_location('headset_test', Path(__file__).resolve().parents[1]/'tools/headset_test.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class HeadsetTestTests(unittest.TestCase):
    def test_desktop_power_uses_hosted_cold_start_and_one_exclusive_eye_reader(self):
        import io
        import os
        import tempfile
        from contextlib import redirect_stdout, redirect_stderr
        from sranipal_linux.frame_lease import FrameLease
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=tmp), patch.object(
                runner, 'discover_eye_usb') as usb, patch.object(runner, 'discover_eye_status_hid') as hid, patch.object(
                runner, 'discover_facial_cameras') as facial, patch.object(
                runner, 'capture', return_value={'capture_passed': True}) as capture, redirect_stdout(
                io.StringIO()), redirect_stderr(io.StringIO()):
            for arguments in (['--preflight'], ['--offline'], ['--run', 'both'], ['--run', 'hid'],
                              ['--run', 'eye', '--eye-keepalive']):
                with self.assertRaises(SystemExit):
                    runner.main([*arguments, '--desktop-eye-power'])
            with FrameLease(('eye',), preserve_existing=True):
                self.assertEqual(runner.main(['--run', 'eye', '--desktop-eye-power']), 1)
            capture.assert_not_called()
            self.assertEqual(runner.main(['--run', 'eye', '--desktop-eye-power']), 0)
            options = eye_service_cli.parser().parse_args(capture.call_args.args[1][3:])
            self.assertTrue(options.desktop_eye_power and options.wake_on_discovery)
            self.assertEqual((options.device, options.device_wait, options.runtime_ports), ('auto', 10., [0, 0]))
            self.assertIsNone(options.hid_node)
            self.assertEqual(options.association, 'wearable-only')
            self.assertTrue(options.diagnostics and options.require_fresh_output)
            self.assertTrue(capture.call_args.kwargs['gaze_only'] and capture.call_args.kwargs['desktop_eye_power'])
            usb.assert_not_called()
            hid.assert_not_called()
            facial.assert_not_called()

    def test_desktop_power_acceptance_requires_streaming_exchange_and_moving_wearable_gaze(self):
        producer = """
import sys, time
from sranipal_linux.frames import EyeDataV2, publish
for i in range(12):
    if sys.argv[1] == 'gaze':
        frame = EyeDataV2()
        frame.frame_sequence = i
        for eye in (frame.verbose.left, frame.verbose.right):
            eye.validity = 2
            eye.direction.x = i * .02
        publish(frame)
    time.sleep(.025)
"""
        def outcome(attempts, successes, last_result):
            return dict(attempts=attempts, successes=successes, last_result=last_result)

        success, missing, failure = outcome(1, 1, 0), outcome(0, 0, None), outcome(1, 0, 4)
        recovered, later_failure = outcome(2, 1, 0), outcome(2, 1, 2)
        for name, startup, discovery, streaming_poll, final_poll, wearable, gaze, passed in [
                ('working', success, recovered, success, success, 24, True, True),
                ('frames_only', missing, missing, missing, missing, 24, True, False),
                ('startup_failed', failure, success, success, success, 24, True, False),
                ('discovery_failed', success, failure, success, success, 24, True, False),
                ('startup_only', success, success, missing, missing, 24, True, False),
                ('periodic_only_after_stream', success, success, missing, success, 24, True, False),
                ('later_periodic_error', success, success, success, later_failure, 24, True, False),
                ('no_wearable_events', success, success, success, success, 0, True, False),
                ('no_sdk_frames', success, success, success, success, 24, False, False)]:
            def snapshot(periodic):
                phases = dict(startup=startup, discovery=discovery, periodic=periodic)
                return dict(valid_status_reports=20, power_exchanges=sum(s['attempts'] for s in phases.values()),
                            power_results_by_phase=phases)
            status = dict(service_state='streaming', clock_synchronized=True, rejected_sync_samples=0,
                          streaming_wearable_events=wearable, hid_keepalive=snapshot(streaming_poll))
            final = snapshot(final_poll)
            with self.subTest(name=name), patch.object(runner, 'read_status', return_value=status), patch.object(
                    runner, 'read_trial_report', return_value={'hid': final}):
                report = runner.capture('eye', [sys.executable, '-c', producer, 'gaze' if gaze else 'empty'],
                                        gaze_only=True, desktop_eye_power=True)
                check = report['desktop_eye_power']
                self.assertEqual(check['outcomes'], final['power_results_by_phase'])
                self.assertEqual(check['periodic_success_observed_while_streaming'], bool(streaming_poll['successes']))
                self.assertEqual(check['passed'], passed)
                self.assertEqual(report['capture_passed'], passed)

    def test_wink_cycles_require_one_held_closed_eye_and_a_valid_open_other_eye(self):
        from sranipal_linux.frames import EyeDataV2
        for mode in ('left', 'right', 'duplicated', 'brief', 'invalid-other',
                     'gap', 'repeated', 'out-of-range', 'interrupted-hold'):
            with self.subTest(mode=mode):
                frame = EyeDataV2()
                stats = {side: runner.EyeWinkObservation() for side in ('left', 'right')}
                closed = [0.]*14 if mode != 'brief' else [0.]*2
                if mode == 'interrupted-hold':
                    closed[7] = .5
                values = [1., 1., .5, *closed, .5, 1., 1.]
                for i, value in enumerate(values):
                    left, right = frame.verbose.left, frame.verbose.right
                    left.validity = right.validity = 8
                    left.openness, right.openness = value, 1.
                    if mode == 'right':
                        left.openness, right.openness = 1., value
                    if mode == 'duplicated':
                        right.openness = value
                    if mode == 'invalid-other' and i == 10:
                        right.validity = 0
                    if mode == 'out-of-range':
                        right.openness = float('inf')
                    stamp = i*50_000_000
                    if mode == 'gap' and i >= 10:
                        stamp += 200_000_000
                    if mode == 'repeated':
                        stamp = 0
                    stats['left'].observe(left, right, stamp)
                    stats['right'].observe(right, left, stamp)
                self.assertEqual({s: v.cycles for s, v in stats.items()},
                                 {'left': int(mode == 'left'), 'right': int(mode == 'right')})

    def test_directed_wink_capture_rejects_swapped_or_duplicated_sides_and_missing_module_values(self):
        from unittest.mock import Mock
        producer = """
import sys,time
from sranipal_linux.frames import EyeDataV2,publish
values = [1.]*3 + [0.]*14 + [1.]*3
if sys.argv[1] == 'alternating':
    values *= 2
for i,value in enumerate(values):
    frame=EyeDataV2(); frame.frame_sequence=i
    for side in ('left','right'):
        eye=getattr(frame.verbose,side)
        eye.validity=10; eye.direction.x=i*.01
        active = ('left' if i < 20 else 'right') if sys.argv[1]=='alternating' else sys.argv[1]
        eye.openness=value if active in (side,'both') else 1.
    publish(frame)
    time.sleep(.05)
"""
        for mode, target, matches in (('left', 'left', 1), ('right', 'left', 1),
                                      ('both', 'left', 1), ('left', 'both', 1),
                                      ('left', 'left', 0), ('alternating', 'both', 1)):
            with self.subTest(mode=mode, target=target, matches=matches):
                probe = Mock(child=None, error=None)
                probe.report.return_value = {'passed':True, 'matched_wink_updates':{'left':matches, 'right':matches}}
                with patch.object(runner,'read_status',side_effect=FileNotFoundError):
                    report = runner.capture('eye', [sys.executable,'-c',producer,mode],
                                            gaze_only=True, check_winks=target, module_trial=probe)
                expected = (mode == 'left' and target == 'left') or mode == 'alternating'
                self.assertEqual(report['wink_check_passed'], expected)
                self.assertEqual(report['capture_passed'], expected and matches == 1)
                self.assertEqual(report['wink_target'], target)
                probe.close.assert_called_once()

    def test_wink_cli_accepts_directed_and_wearable_trials_but_rejects_non_eye_runs(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        eye = EyeUsbCandidate('1-1', '/dev/bus/usb/001/004', '1-1')
        with patch.object(runner,'discover_eye_usb',return_value=[eye]), patch.object(
                runner,'discover_facial_cameras',return_value=[]), patch.object(
                runner,'discover_eye_status_hid',return_value=[]), patch.object(
                runner,'accessible',return_value=True), patch.object(
                runner,'capture',return_value={'capture_passed':True}) as trial, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            for choice in ([], ['left'], ['right']):
                self.assertEqual(runner.main(['--run','eye','--gaze-only','--check-winks',*choice]),0)
                self.assertEqual(trial.call_args.kwargs['check_winks'],choice[0] if choice else 'both')
                options = eye_service_cli.parser().parse_args(trial.call_args.args[1][3:])
                self.assertEqual(options.association,'wearable-only')
            for mode in ('lip', 'both', 'hid'):
                with self.assertRaises(SystemExit):
                    runner.main(['--run',mode,'--check-winks'])

    def test_half_open_trial_requests_images_and_can_check_vrcft(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from types import SimpleNamespace
        from unittest.mock import Mock
        eye = EyeUsbCandidate('1-1', '/dev/bus/usb/001/004', '1-1')
        factory = Mock()
        with patch.object(runner,'discover_eye_usb',return_value=[eye]), patch.object(
                runner,'discover_facial_cameras',return_value=[]), patch.object(
                runner,'discover_eye_status_hid',return_value=[]), patch.object(
                runner,'accessible',return_value=True), patch.object(
                runner,'capture',return_value={'capture_passed':True}) as trial, patch.dict(
                sys.modules, vrcft_eye_trial=SimpleNamespace(ModuleEyeTrial=factory, ModuleLipTrial=Mock())), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(['--run','eye','--check-half-open','--check-vrcft']),0)
            options = eye_service_cli.parser().parse_args(trial.call_args.args[1][3:])
            self.assertNotEqual(options.association,'wearable-only')
            self.assertTrue(trial.call_args.kwargs['check_half_open'])
            self.assertEqual(options.runtime_ports,[0,0])
            self.assertIs(trial.call_args.kwargs['module_trial'],factory.return_value)
            for flags in (['--run','eye','--gaze-only'], ['--run','lip']):
                with self.assertRaises(SystemExit):
                    runner.main([*flags,'--check-half-open'])

    def test_binary_blinks_do_not_pass_sustained_partial_openness_check(self):
        producer = """
import sys,time
from sranipal_linux.frames import EyeDataV2,publish
partial = .5 if sys.argv[1]=='partial' else 0.
for i, value in enumerate([1.]*3 + [partial]*14 + [0.]*3 + [1.]*3):
    frame=EyeDataV2(); frame.frame_sequence=i
    for eye in (frame.verbose.left,frame.verbose.right):
        eye.validity=10; eye.openness=value; eye.direction.x=i*.01
    publish(frame)
    time.sleep(.05)
"""
        for mode in ('binary','partial'):
            with self.subTest(mode=mode), patch.object(runner,'read_status',return_value={
                    'image_updates_by_eye':[2,2],'pixel_changes_by_eye':[1,1],
                    'service_state':'streaming','clock_synchronized':True,'rejected_sync_samples':0,
                    'image_pipeline_frames':23,'mean_image_pipeline_ms':6.5,'last_image_pipeline_ms':7.}):
                result = runner.capture('eye',[sys.executable,'-c',producer,mode],
                                        check_blinks=True,check_half_open=True)
                self.assertTrue(result['blink_check_passed'])
                self.assertEqual(result['half_open_check_passed'], mode=='partial')
                self.assertEqual(result['capture_passed'], mode=='partial')
                self.assertEqual(result['mean_image_pipeline_ms'],6.5)
                self.assertEqual(result['image_pipeline_frames'],23)

    def test_invalid_or_stalled_openness_cannot_form_a_continuous_hold(self):
        from sranipal_linux.frames import EyeDataV2
        frame=EyeDataV2(); eye=frame.verbose.left
        for mode in ('valid','invalid','gap','repeated'):
            stats=runner.EyeExpressionObservation()
            for i in range(13):
                eye.openness=.5
                eye.validity=0 if mode=='invalid' and i==6 else 8
                stamp=i*50_000_000
                if mode=='gap' and i>=6: stamp+=200_000_000
                if mode=='repeated': stamp=0
                stats.observe(eye,frame.left_expression,stamp)
            self.assertEqual(stats.longest_intermediate_ns>=500_000_000, mode=='valid')

    def test_sustained_duration_reaches_tracker_and_capture_deadline(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        cam = FacialCameraCandidate('/dev/video3','0bb4:0321','HTC Multimedia Camera',0,'usb1')
        with patch.object(runner,'discover_eye_usb',return_value=[]), patch.object(
                runner,'discover_facial_cameras',return_value=[cam]), patch.object(runner,'accessible',return_value=True), patch(
                'sranipal_linux.lip_v4l2.probe_capture_node',return_value=True), patch.object(
                runner,'capture',return_value={'capture_passed':True}) as trial, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(['--run','lip','--duration','60']),0)
            opts = lip_service_cli.parser().parse_args(trial.call_args.args[1][3:])
            self.assertEqual((opts.duration,trial.call_args.kwargs['duration']),(60,60))
            for flags in (['--run','lip','--duration','0'], ['--run','hid','--duration','10']):
                with self.assertRaises(SystemExit):
                    runner.main(flags)

    def test_joint_trial_reports_producer_rate_without_treating_cadence_as_joint_tracking(self):
        from unittest.mock import Mock
        with patch.object(sys, 'path', [str(Path(runner.__file__).parent), *sys.path]):
            import combined_headset_trial as joint
        counts = iter(range(1,20))
        def status(**kwargs):
            self.assertEqual(kwargs['module'],'face')
            count = next(counts) * 60
            return {'frames_published':count, 'last_frame_monotonic_ns':count*20_000_000,
                    'camera_reported_fps':60., 'mean_capture_to_output_ms':8.,
                    'capture_to_output_samples':count, 'captures_over_frame_interval':2}
        probe = Mock(child=None)
        probe.report.return_value = {'passed':False}
        with patch.object(joint,'CombinedModuleTrial',return_value=probe), patch.object(joint,'read_status',side_effect=status):
            producer = [sys.executable,'-c','import time; time.sleep(.65)']
            report = joint.capture(producer,producer,None,None,duration=1)
        self.assertFalse(report['capture_passed'])
        timing = report['facial_timing']
        self.assertEqual(timing['publication_rate_hz'],50.)
        self.assertEqual(timing['mean_capture_to_output_ms'],8.)
        self.assertEqual(timing['captures_over_frame_interval'],2)
        probe.start.assert_not_called()

    def test_fixation_trial_waits_for_private_stream_and_checks_graceful_shutdown(self):
        from sranipal_linux import gaze_validation
        producer = """
import sys,time
from sranipal_linux.frames import EyeDataV2,publish
try:
    sample = EyeDataV2()
    sample.frame_sequence = 123
    publish(sample)
    time.sleep(20)
except KeyboardInterrupt:
    sys.exit(int(sys.argv[1]))
"""
        def measure(presenter, read, *, report, **options):
            self.assertEqual(read().data.frame_sequence,123)
            self.assertEqual(options, dict(seconds=2.,settle_seconds=2.))
            report['targets'].append({'binocular_samples': 1})
        with patch.object(gaze_validation,'fixation_presenter'), patch.object(gaze_validation,'measure_fixations',side_effect=measure):
            self.assertEqual(runner.fixation_trial([sys.executable,'-c',producer,'0'],'overlay'),
                             {'targets':[{'binocular_samples': 1}], 'presentation_backend':'openvr', 'trial_complete': True})
            incomplete = {}
            with self.assertRaisesRegex(RuntimeError,'shutdown returned 1'):
                runner.fixation_trial([sys.executable,'-c',producer,'1'],'overlay',report=incomplete)
            self.assertEqual(incomplete['targets'], [{'binocular_samples': 1}])
            self.assertFalse(incomplete['trial_complete'])
            with self.assertRaisesRegex(RuntimeError,'before fixation measurement finished'):
                runner.fixation_trial([sys.executable,'-c','pass'],'overlay')

    def test_fixation_command_uses_wearable_only_without_profile_changes(self):
        from contextlib import redirect_stdout, redirect_stderr
        from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
        import io
        hid = EyeHidCandidate('/dev/hidraw3','1-4.2')
        targets = [{'binocular_samples': 0} for _ in WINDOWS_FIVE_TARGETS]
        with patch.object(runner,'discover_eye_status_hid',return_value=[hid]), patch.object(
                runner,'discover_eye_usb',return_value=[]), patch.object(runner,'discover_facial_cameras',return_value=[]), patch.object(
                runner,'accessible',return_value=True), patch.object(runner,'fixation_trial',return_value={'targets':targets}) as trial, \
                patch.dict(runner.os.environ, SRANIPAL_LINUX_CALIBRATION_BACKEND='openxr'), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(['--run','fixation','--eye-keepalive']),2)
        self.assertEqual(trial.call_args.kwargs['backend'], 'openxr')
        args = eye_service_cli.parser().parse_args(trial.call_args.args[0][3:])
        self.assertEqual((args.association,args.startup_calibration,args.duration),('wearable-only','off',50))
        self.assertTrue(args.hid_request_status)
        self.assertFalse(args.calibration_api or args.reconnect or args.require_fresh_output)

    def test_interrupted_fixation_prints_only_completed_observations(self):
        from contextlib import redirect_stdout, redirect_stderr
        import io
        import json
        for error, expected in ((RuntimeError('producer exited'), 1), (KeyboardInterrupt(), 130)):
            def interrupt(*args, report, **kwargs):
                report['targets'].append({'binocular_samples': 7})
                raise error
            with self.subTest(error=type(error).__name__), patch.object(runner,'discover_eye_usb',return_value=[]), \
                    patch.object(runner,'discover_facial_cameras',return_value=[]), \
                    patch.object(runner,'service_command',return_value=[]), patch.object(runner,'fixation_trial',side_effect=interrupt), \
                    redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runner.main(['--run','fixation']),expected)
                report = json.loads(output.getvalue())
                self.assertFalse(report['trial_complete'])
                self.assertEqual(report['targets'], [{'binocular_samples': 7}])
                self.assertEqual(report['error'], str(error) or type(error).__name__)

    def test_binocular_coverage_uses_reported_openness_and_both_validity_bits(self):
        from types import SimpleNamespace
        stats = runner.BinocularGazeCoverage()
        self.assertIsNone(stats.report()['all']['valid_fraction'])
        def eye(validity, openness):
            return SimpleNamespace(validity=validity, openness=openness)
        for left,right in ((eye(10,1),eye(10,.9)), (eye(8,1),eye(10,.9)),
                           (eye(8,.2),eye(10,.9)), (eye(10,.6),eye(10,.8)),
                           (eye(2,.8),eye(10,.9))):
            stats.observe(left,right)
        groups = stats.report()
        self.assertEqual(groups['both_open'], dict(sampled_frames=2,binocular_gaze_valid_frames=1,valid_fraction=.5))
        self.assertEqual(groups['at_least_one_closed']['valid_fraction'],0)
        self.assertEqual(groups['intermediate']['valid_fraction'],1)
        self.assertEqual(groups['openness_unavailable']['valid_fraction'],1)
        self.assertEqual(groups['all']['valid_fraction'],3/5)

    def test_offline_rehearsal_skips_device_discovery(self):
        from contextlib import redirect_stdout
        import io
        import json
        with patch.object(runner, 'discover_eye_usb', side_effect=AssertionError), patch.object(
            runner, 'discover_facial_cameras', side_effect=AssertionError
        ), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(['--offline']), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['mode'], 'synthetic')
        self.assertEqual(set(result['frames']), {'eye', 'lip', 'lip-v1'})

    def test_native_eye_trial_preserves_active_writer_and_offline_rehearsal_skips_discovery(self):
        import io
        import os
        import tempfile
        from contextlib import redirect_stdout, redirect_stderr
        from sranipal_linux.frame_lease import FrameLease
        eye = EyeUsbCandidate('1-1', '/dev/bus/usb/001/004', '1-1')
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with FrameLease(('eye',)), patch.object(runner, 'discover_eye_usb', side_effect=AssertionError), \
                    patch.object(runner, 'offline_rehearsal', return_value={}) as rehearsal:
                self.assertEqual(runner.main(['--run', 'eye', '--rust-eye-prediction']), 1)
                self.assertEqual(runner.main(['--offline', '--rust-eye-prediction']), 0)
                rehearsal.assert_called_once_with(rust_eye_prediction=True)
                for args in [('--run','eye','--gaze-only'), ('--run','lip'), ('--run','both'), ('--preflight',)]:
                    with self.assertRaises(SystemExit):
                        runner.main([*args, '--rust-eye-prediction'])
            with patch.object(runner, 'discover_eye_usb', return_value=[eye]), \
                    patch.object(runner, 'discover_facial_cameras', return_value=[]), \
                    patch.object(runner, 'accessible', return_value=True), \
                    patch.object(runner, 'capture', return_value={'capture_passed': True}) as capture:
                self.assertEqual(runner.main(['--run', 'eye', '--rust-eye-prediction', '--check-half-open']), 0)
                options = eye_service_cli.parser().parse_args(capture.call_args.args[1][3:])
                self.assertTrue(options.rust_eye_prediction)
                self.assertTrue(capture.call_args.kwargs['rust_eye_prediction'])
                self.assertTrue(capture.call_args.kwargs['check_half_open'])

    def test_preflight_reports_each_target_without_launching_capture(self):
        import io
        import json
        from contextlib import redirect_stdout
        eye = EyeUsbCandidate('1-1', '/dev/bus/usb/001/004', '1-1')
        with patch.object(runner, 'discover_eye_usb', return_value=[eye]), patch.object(
            runner, 'discover_facial_cameras', return_value=[]
        ), patch.object(runner, 'offline_rehearsal', return_value={'mode':'synthetic'}), patch.object(
            runner, 'accessible', return_value=True
        ), patch.object(runner, 'discover_eye_status_hid', return_value=()), patch.object(
            runner, 'capture', side_effect=AssertionError
        ), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(['--preflight']), 1)
        report = json.loads(output.getvalue())
        self.assertFalse(report['both_targets_available'])
        self.assertTrue(report['checks']['eye']['target_available'])
        self.assertFalse(report['checks']['eye']['keepalive_trial_available'])
        self.assertFalse(report['checks']['lip']['target_available'])

    def test_preflight_distinguishes_access_to_wake_hid_from_enumerated_tobii(self):
        import io
        import json
        from contextlib import redirect_stdout
        candidate = EyeHidCandidate('/dev/hidraw3', '1-4.2')
        other = EyeHidCandidate('/dev/hidraw4', '1-5.2')
        for candidates, accessible, ready in (((candidate,), True, True), ((candidate,), False, False),
                                              ((candidate, other), True, False)):
            with self.subTest(candidates=candidates, accessible=accessible), patch.object(
                    runner, 'discover_eye_usb', return_value=()), patch.object(
                    runner, 'discover_eye_status_hid', return_value=candidates), patch.object(
                    runner, 'discover_facial_cameras', return_value=()), patch.object(
                    runner, 'accessible', return_value=accessible), patch.object(
                    runner, 'offline_rehearsal', return_value={}), patch.object(
                    runner, 'LinuxHid', side_effect=AssertionError), patch.object(
                    runner, 'capture', side_effect=AssertionError), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runner.main(['--preflight']), 1)
            eye = json.loads(output.getvalue())['checks']['eye']
            self.assertFalse(eye['target_available'])
            self.assertEqual(eye['keepalive_trial_available'], ready)
            self.assertEqual('keepalive_error' in eye, not ready)

    def test_passive_hid_stage_without_camera(self):
        import io
        import json
        from contextlib import redirect_stdout
        candidate = EyeHidCandidate('/dev/hidraw3','1-4.2')
        with patch.object(runner,'discover_eye_usb',return_value=()), patch.object(
            runner,'discover_facial_cameras',return_value=()
        ), patch.object(runner,'discover_eye_hid',return_value=(candidate,)), patch.object(
            runner,'discover_eye_status_hid',return_value=(candidate,)
        ), patch.object(runner,'LinuxHid') as opener:
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runner.main([]),0)
            inventory=json.loads(output.getvalue())
            self.assertEqual(inventory['eye_usb'],[])
            self.assertTrue(inventory['htc_control_hid'][0]['status_usage_matched'])
            opener.assert_not_called()
            hid=opener.return_value.__enter__.return_value
            for reports,code in (([None],2),([b'\x03\xd0\x2c'+bytes(61),None],0),
                                 ([OSError('disconnected')],1)):
                hid.read.side_effect=reports
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(runner.main(['--run','hid']),code)
                opener.assert_called_with(candidate.node,writable=False)
                self.assertEqual(json.loads(output.getvalue())['feature_reports_sent'],0)
            self.assertEqual(hid.require_status_usage.call_count,3)
            hid.serial_bytes.assert_not_called()
            hid.send_feature.assert_not_called()

    def test_reassigned_hid_node_does_not_send_a_wake_request(self):
        import io
        from contextlib import redirect_stderr
        candidate = EyeHidCandidate('/dev/hidraw3','1-4.2')
        with patch.object(runner,'discover_eye_usb',return_value=()), patch.object(
                runner,'discover_facial_cameras',return_value=()), patch.object(
                runner,'discover_eye_status_hid',return_value=(candidate,)), patch.object(
                runner,'LinuxHid') as opener, patch.object(runner,'observe') as observe:
            hid = opener.return_value.__enter__.return_value
            hid.require_usb_port.side_effect = ValueError('USB port changed')
            with redirect_stderr(io.StringIO()):
                self.assertEqual(runner.main(['--run','hid','--eye-keepalive']),1)
            hid.require_usb_port.assert_called_once_with(candidate.usb_topology)
            hid.serial_bytes.assert_not_called()
            observe.assert_not_called()

    def test_explicit_hid_request_rechecks_usage_and_sends_only_status(self):
        import io
        import json
        from contextlib import redirect_stdout
        from sranipal_linux.eye_hid import build_status_request
        candidate = EyeHidCandidate('/dev/hidraw3','1-4.2')
        with patch.object(runner,'discover_eye_usb',return_value=()), patch.object(
            runner,'discover_facial_cameras',return_value=()
        ), patch.object(runner,'discover_eye_status_hid',return_value=(candidate,)), patch.object(
            runner,'LinuxHid') as opener:
            hid = opener.return_value.__enter__.return_value
            hid.read.return_value = None
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runner.main(['--run','hid','--request-eye-status']),2)
            opener.assert_called_once_with(candidate.node,writable=True)
            hid.require_status_usage.assert_called_once()
            hid.serial_bytes.assert_not_called()
            hid.send_feature.assert_called_once_with(build_status_request())
            result = json.loads(output.getvalue())
            self.assertEqual(result['keepalive_responses_sent'],0)
            self.assertFalse(result['eye_usb_present_after'])

    def test_same_previews_go_to_presence_model_in_each_half_order(self):
        import numpy as np
        from sranipal_linux.lip_tracker import LipTracker
        seen = []
        def predict(tracker,image):
            seen.append((int(image[0,0]), int(image[0,400])))
            return [float(image[0,0]) / 255]
        frame = np.zeros((400,800),dtype=np.uint8)
        frame[:,400:] = 255
        with patch.object(LipTracker,'predict_image',predict):
            report = runner.compare_lip_packing([frame.tobytes()])
        self.assertEqual(seen, [(0,255),(255,0)])
        self.assertEqual(report['native']['at_or_above_threshold'],0)
        self.assertEqual(report['swapped']['at_or_above_threshold'],1)

    def test_compare_packing_preserves_absolute_labels_for_swapped_preview(self):
        import numpy as np
        from sranipal_linux.lip_tracker import LipTracker
        image = np.zeros((400,800),dtype=np.uint8)
        image[:,:400] = 255
        def predict(tracker, pixels):return [pixels[0,0] / 255.]
        with patch.object(LipTracker,'predict_image',predict):
            report = runner.compare_lip_packing([image.tobytes()], preview_packing='swap-halves')
            unknown = runner.compare_lip_packing([image.tobytes()], preview_packing=None)
        self.assertEqual(report['native']['at_or_above_threshold'],0)
        self.assertEqual(report['swapped']['at_or_above_threshold'],1)
        self.assertEqual(unknown, {'as_published':report['swapped'], 'opposite':report['native']})

    def test_sensor_trial_uses_queried_packing_unless_overridden(self):
        from contextlib import redirect_stdout,redirect_stderr
        import io
        cam = FacialCameraCandidate('/dev/video3','0bb4:0321','HTC Multimedia Camera',0,'usb1')
        with patch.object(runner,'discover_eye_usb',return_value=()), patch.object(
                runner,'discover_facial_cameras',return_value=[cam]), patch.object(
                runner,'accessible',return_value=True), patch(
                'sranipal_linux.lip_v4l2.probe_capture_node',return_value=True), patch.object(
                runner,'capture',return_value={'capture_passed':True}) as trial:
            for extra, packing in (([],'query-uvc'), (['--lip-packing','native'],'native')):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(runner.main(['--run','lip','--configure-facial-sensor',*extra]),0)
                opts = lip_service_cli.parser().parse_args(trial.call_args.args[1][3:])
                self.assertEqual(opts.packing,packing)
                self.assertTrue(opts.configure_facial_sensor)

    def test_eye_capture_keeps_hid_active_while_waiting_for_tobii(self):
        hid = EyeHidCandidate('/dev/hidraw3','1-4.2')
        with patch.object(runner,'accessible',return_value=True):
            cmd = runner.service_command('eye',[],[],wake_hid=hid)
        args = eye_service_cli.parser().parse_args(cmd[3:])
        self.assertEqual((args.hid_node,args.hid_sysfs,args.device,args.device_wait),('auto','1-4.2','auto',8))
        self.assertTrue(args.hid_request_status)
        self.assertFalse(args.reconnect or args.calibration_api or args.device_control_api)

    def test_first_capture_uses_bounded_standalone_services(self):
        eyes = [EyeUsbCandidate('1-1', '/dev/bus/usb/001/004', '1-1')]
        cam = FacialCameraCandidate('/dev/video3','0bb4:0321','HTC Multimedia Camera',0,'usb1')
        with patch.object(runner, 'accessible', return_value=True), patch(
            'sranipal_linux.lip_v4l2.probe_capture_node', return_value=True
        ):
            eye = eye_service_cli.parser().parse_args(runner.service_command('eye',eyes,[])[3:])
            lip = lip_service_cli.parser().parse_args(runner.service_command('lip',[],[cam])[3:])
        self.assertEqual((eye.info_method,eye.clock_method,eye.duration),('query','auto',15))
        self.assertEqual((eye.device, eye.device_sysfs), ("auto", eyes[0].sysfs_name))
        self.assertTrue(eye.require_fresh_output and lip.require_fresh_output)
        self.assertEqual(eye.subscription_fields,'service-empty')
        self.assertTrue(eye.allow_partial_measurements)
        self.assertTrue(eye.diagnostics)
        self.assertFalse(any((eye.hid_node,eye.runtime_ports,eye.reconnect,eye.calibration_api,
                              eye.calibration_console,eye.device_control_api,eye.calibration_restore_file)))
        self.assertEqual((lip.node,lip.packing,lip.capture_backend,lip.duration),('auto','native','v4l2',15))
        self.assertEqual(lip.version, 'both')
        self.assertTrue(lip.diagnostics)
        self.assertFalse(lip.reconnect)
        from dataclasses import replace
        self.assertEqual(lip.usb_id,'0bb4:0321')
        self.assertEqual(lip.camera_id,cam.camera_id)
        self.assertEqual(replace(cam,node='/dev/video8').camera_id,cam.camera_id)
        for replacement in (replace(cam, sysfs_device='usb2'), replace(cam, usb_serial=b'other'),
                            replace(cam, video_index=1)):
            with self.subTest(camera=replacement), self.assertRaises(RuntimeError):
                lip_service_cli.run(lip,discover=lambda:(replacement,),runtime_factory=self.fail)
        from unittest.mock import Mock
        moved = replace(cam,node='/dev/video8')
        runtime = Mock()
        runtime.step_host_monotonic.side_effect = KeyboardInterrupt
        factory = Mock(return_value=runtime)
        with patch('sranipal_linux.lip_v4l2.probe_capture_node', return_value=True):
            self.assertEqual(lip_service_cli.run(lip,discover=lambda:(replace(cam,sysfs_device='other'), moved),
                                                 runtime_factory=factory),2)
        self.assertEqual(factory.call_args.args, (moved,))
        replacement=FacialCameraCandidate(cam.node,'0bb4:030c',cam.name,0,'other')
        with self.assertRaises(RuntimeError):
            lip_service_cli.run(lip,discover=lambda:(replacement,),runtime_factory=self.fail)

    def test_first_capture_requires_positive_camera_format_probe(self):
        cam = FacialCameraCandidate('/dev/video3','0bb4:0321','HTC Multimedia Camera',0,'usb1')
        with patch('sranipal_linux.lip_v4l2.probe_capture_node', return_value=None), patch.object(
            runner.os.path, 'exists', return_value=True
        ):
            with self.assertRaisesRegex(RuntimeError, 'TRY_FMT'):
                runner.service_command('lip', [], [cam])

    def test_first_capture_reports_enumerated_camera_without_video_node(self):
        cam = FacialCameraCandidate('/dev/video99999','0bb4:0321','HTC Multimedia Camera',0,'usb1')
        with self.assertRaisesRegex(RuntimeError, 'found in sysfs.*video99999'):
            runner.service_command('lip', [], [cam])

    def test_first_capture_rejects_name_only_camera(self):
        cam = FacialCameraCandidate('/dev/video0','0bb4:030c','HTC Multimedia Camera',0,'usb1')
        with self.assertRaises(RuntimeError):
            runner.service_command('lip',[],[cam])

    def test_capture_checks_validity_movement_and_service_exit(self):
        producer = """
import sys,time
from sranipal_linux.frames import EyeDataV2,LipWire,LipWireV1,publish
kind,valid,code=sys.argv[1:]
for number in range(4):
    if kind=='eye':
        frame=EyeDataV2()
        frame.frame_sequence=number
        frame.verbose.improvements.count=2
        frame.verbose.improvements.items[:2]=[4,4]
        for eye in (frame.verbose.left,frame.verbose.right):
            eye.validity=int(valid) if valid!='left' else 2
            eye.direction.x=number*.1
        if valid=='left':frame.verbose.right.validity=0
    else:
        frame=LipWire()
        frame.frame=number
        frame.weights[0 if valid=='sideways' else 3]=number*.1
        legacy=LipWireV1()
        legacy.frame=number
        legacy.time=int(valid=='mismatch')
        legacy.weights[26 if valid=='presenceonly' else 0]=0 if valid=='staticlegacy' else number*.1
        if valid!='nolegacy':publish(legacy)
    publish(frame)
    time.sleep(.055)
sys.exit(int(code))
"""
        for kind,valid,code,expected in [('eye',2,0,True),('eye',0,0,False),('eye','left',0,False),
                                         ('lip',0,0,True),('lip','frozen',0,True),('lip','unknown',0,True),('lip','sideways',0,True),('lip',0,1,False),('lip','staticlegacy',0,True),
                                         ('lip','presenceonly',0,True),('lip','mismatch',0,True),('lip','nolegacy',0,True)]:
            with self.subTest(kind=kind,valid=valid,code=code):
                status = {} if valid=='unknown' else {'pixel_changes':0 if valid=='frozen' else 1}
                with patch.object(runner,'read_status',return_value=status):
                    result=runner.capture(kind,[sys.executable,'-c',producer,kind,str(valid),str(code)])
                self.assertGreaterEqual(result['distinct_sequences'],2)
                self.assertEqual(result['movement_observed'],expected)
                if kind=='eye':
                    self.assertEqual(result['sampled_tracking_improvements'],[
                        {'code':4,'name':'TRACKING_IMPROVEMENT_INCREASE_EYE_RELIEF',
                         'sampled_frames':result['distinct_sequences']}])
                if valid=='left':
                    self.assertGreaterEqual(result['gaze_by_eye']['left']['valid_samples'],2)
                    self.assertGreater(result['gaze_by_eye']['left']['max_component_span'],.01)
                    self.assertEqual(result['gaze_by_eye']['right'],{'valid_samples':0,'max_component_span':0.})
                    self.assertEqual(result['usable_samples'],0)
                # Valid gaze without camera diagnostics must not pass the eye test.
                self.assertEqual(result['capture_passed'],expected and kind=='lip' and valid not in ('sideways','frozen','unknown','staticlegacy','presenceonly','mismatch','nolegacy'))
                if valid in ('mismatch','nolegacy'):
                    self.assertEqual(result['matched_legacy_sequences'],0)
                if valid=='staticlegacy':
                    self.assertGreaterEqual(result['matched_legacy_sequences'],2)
                    self.assertEqual(result['legacy_weight_span'],0)
                if valid=='presenceonly':
                    self.assertGreater(result['legacy_weight_span'], .01)
                    self.assertEqual(result['legacy_expression_span'], 0)
                    self.assertGreater(result['sdk_jaw_open_span'], .01)
                if valid=='sideways':
                    self.assertEqual(result['sdk_jaw_open_span'],0.)
                    self.assertGreater(result['max_component_span'],.01)

    def test_publication_rate_uses_producer_counts_and_intervals(self):
        rate=runner.PublicationRate()
        rate.observe(0,None)
        self.assertIsNone(rate.hz())
        rate.observe(40,9000000000)
        rate.observe(40,9000000000)
        self.assertIsNone(rate.hz())
        rate.observe(70,9250000000)
        self.assertEqual(rate.hz(),120.)

    def test_face_rate_uses_facial_service_counter(self):
        count=0
        def snapshot(*,module,**kwargs):
            nonlocal count
            self.assertEqual(module,'face')
            count+=1
            return {'frames_published':count*12,'last_frame_monotonic_ns':count*250000000,
                    'camera_reported_fps':60.,'damaged_frames':1,'short_frames':2,'missing_driver_frames':3,
                    'superseded_frames':7,'driver_frame_age_ms':3.5,
                    'driver_sequence_discontinuities':0,'mean_tracker_processing_ms':12.5,
                    'capture_to_output_samples':42,'mean_capture_to_output_ms':14.,'captures_over_frame_interval':3}
        with patch.object(runner,'read_status',side_effect=snapshot):
            result=runner.capture('lip',[sys.executable,'-c','import time; time.sleep(.6)'])
        self.assertEqual(result['publication_rate_hz'],48.)
        self.assertEqual(result['device_reported_rate_hz'],60.)
        self.assertEqual(result['damaged_frames'],1)
        self.assertEqual(result['short_frames'],2)
        self.assertEqual(result['missing_driver_frames'],3)
        self.assertEqual(result['superseded_frames'],7)
        self.assertEqual(result['driver_frame_age_ms'],3.5)
        self.assertEqual(result['driver_sequence_discontinuities'],0)
        self.assertEqual(result['mean_tracker_processing_ms'],12.5)
        self.assertEqual(result['capture_to_output_samples'],42)
        self.assertEqual(result['mean_capture_to_output_ms'],14.)
        self.assertEqual(result['captures_over_frame_interval'],3)
        self.assertFalse(result['capture_passed'])

    def test_no_gaze_frames_reports_clock_rejections(self):
        status={'service_state':'streaming','clock_synchronized':False,'rejected_sync_samples':2,
                'usb_device_info':{'/hw/platformtype':'VR4U2P2'}, 'clock_method':'legacy',
                'usb_input_queue':{'depth':4, 'transfer_bytes':16384, 'transfers_received':7,
                                   'bytes_received':1300, 'poll_timeouts':2},
                'streaming_image_events':8,'streaming_wearable_events':3,'unsynchronized_measurements':3,
                'clock_age_dropped_measurements':0}
        with patch.object(runner,'read_status',return_value=status):
            result=runner.capture('eye',[sys.executable,'-c','import time; time.sleep(.25)'])
        self.assertEqual(result['distinct_sequences'],0)
        self.assertFalse(result['capture_passed'])
        self.assertEqual(result['usb_device_info'],{'/hw/platformtype':'VR4U2P2'})
        self.assertEqual(result['clock_method'],'legacy')
        self.assertEqual(result['usb_input_queue'], status['usb_input_queue'])
        self.assertIs(result['clock_synchronized_at_last_streaming_snapshot'],False)
        self.assertEqual(result['rejected_clock_samples_at_last_streaming_snapshot'],2)
        self.assertEqual([result[k] for k in ('streaming_image_events','streaming_wearable_events',
                                              'unsynchronized_measurements','clock_age_dropped_measurements')],[8,3,3,0])

    def test_eye_capture_needs_new_source_images_from_both_cameras(self):
        producer = """
import sys,time
from sranipal_linux.frames import EyeDataV2,publish
for i in range(12):
    frame=EyeDataV2()
    frame.frame_sequence=i
    for eye in (frame.verbose.left,frame.verbose.right):
        eye.validity=2
        eye.direction.x=i*.02
    if sys.argv[1]=="fixed":frame.verbose.right.direction.x=0.
    publish(frame)
    time.sleep(.05)
"""
        for frozen,fixed,pixels in ((True,False,[1,1]),(False,True,[1,1]),(False,False,[1,1]),
                                    (False,False,[1,0]),(False,False,None)):
            seen=[]
            def snapshot(**kwargs):
                seen.append(None)
                ids=[1 if frozen else len(seen),len(seen)]
                return {'frames_published':len(seen)*20,'notified_output_frequency':120.,
                        'image_updates_by_eye':ids,'pixel_changes_by_eye':pixels,
                        'last_publication':{'publication_complete_monotonic_ns':len(seen)*200000000,'images':[{'eye_id':eye,'source_frame':1,
                    'source_timestamp':1} for eye in (0,1)]}}
            with self.subTest(frozen=frozen,fixed=fixed,pixels=pixels), patch.object(runner,'read_status',side_effect=snapshot):
                result=runner.capture('eye',[sys.executable,'-c',producer,'fixed' if fixed else 'moving'])
                self.assertTrue(result['movement_observed'])
                self.assertEqual(result['capture_passed'],not (frozen or fixed) and pixels == [1,1])
                self.assertEqual(result['publication_rate_hz'],100.)
                self.assertEqual(result['device_reported_rate_hz'],120.)
                self.assertEqual(result['distinct_sampled_images_per_eye'],[1,1])
                self.assertEqual(result['image_updates_by_eye'][0],1 if frozen else len(seen))

    def test_blink_trial_requires_valid_cycle_independently_for_each_eye(self):
        producer = """
import sys,time
from sranipal_linux.frames import EyeDataV2,publish
for i, openness in enumerate((.9,.9,.2,.2,.9,.9)):
    f=EyeDataV2()
    f.frame_sequence=i
    for side in ('left','right'):
        eye=getattr(f.verbose,side)
        eye.validity=10 if side=='left' or sys.argv[1]=='both' else 2
        eye.validity |= 4 if side=='left' else 16
        eye.pupil_diameter_mm=3.5
        eye.pupil_position.x=.25
        eye.pupil_position.y=.75
        eye.direction.x=i*.1
        eye.openness=openness
        getattr(f,side+'_expression').squeeze=1-openness
    publish(f)
    time.sleep(.055)
"""
        diagnostics = {'image_updates_by_eye':[6,6], 'pixel_changes_by_eye':[5,5]}
        for mode in ('both','left'):
            with self.subTest(mode=mode), patch.object(runner, 'read_status', return_value=diagnostics):
                result = runner.capture('eye', [sys.executable,'-c',producer,mode], check_blinks=True)
                self.assertEqual(result['capture_passed'], mode == 'both')
                self.assertEqual(result['blink_check_passed'], mode == 'both')
                pupils = result['pupils_by_eye']
                self.assertEqual(pupils['left']['median_diameter_mm'], 3.5)
                self.assertIsNone(pupils['right']['median_diameter_mm'])
                self.assertIsNone(pupils['left']['median_sensor_position_xy'])
                self.assertEqual(pupils['right']['median_sensor_position_xy'], [.25,.75])
                right = result['expressions_by_eye']['right']
                self.assertEqual(right['open_close_open_cycles'], int(mode == 'both'))
                self.assertAlmostEqual(right['expression_spans']['squeeze'], .7, places=5)
                if mode == 'left':
                    self.assertIsNone(right['openness_span'])

        with patch.object(runner, 'read_status', side_effect=FileNotFoundError):
            result = runner.capture('eye', [sys.executable,'-c',producer,'both'], check_blinks=True, gaze_only=True)
        self.assertTrue(result['capture_passed'])
        self.assertEqual(result['eye_trial_scope'], 'wearable-only')
        self.assertTrue(result['binocular_gaze_passed'])
        self.assertTrue(result['blink_check_passed'])
        self.assertIsNone(result['stereo_images_passed'])
        self.assertIsNone(result['expressions_by_eye']['left']['expression_spans'])

    def test_gap_or_invalid_openness_breaks_blink_sequence(self):
        from sranipal_linux.frames import EyeDataV2
        frame = EyeDataV2()
        eye = frame.verbose.left
        for valid_at_close, delay in ((False, 1), (True, 500_000_001)):
            observation = runner.EyeExpressionObservation()
            for value, valid, stamp in ((1.,True,0),(0.,valid_at_close,1),(1.,True,1+delay)):
                eye.openness = value
                eye.validity = 8 if valid else 0
                observation.observe(eye, frame.left_expression, stamp)
            self.assertEqual(observation.cycles, 0)
