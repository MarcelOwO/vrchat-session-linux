"""Exercise the hardware trial command and pass criteria using isolated image replay."""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_headset_test import runner
from test_rust_facial_runtime import EXE, ROOT, command, expression_patterns, write_replay
from test_rust_facial_vrcft import APPLICATION, MODULE, TRIAL
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux.frame_lease import FrameLease, FrameWriterBusy


class RustHeadsetTrialTests(unittest.TestCase):
    def test_checkout_command_uses_preflight_identity_and_only_supported_flags(self):
        camera = FacialCameraCandidate('/dev/video7', '0bb4:0321', 'HTC Multimedia Camera', 0, 'usb1')
        with tempfile.TemporaryDirectory() as reservation, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=reservation), \
                patch.object(sys, 'path', [str(ROOT/'tools'), *sys.path]), \
                patch.object(runner, 'accessible', return_value=True), \
                patch.object(runner, 'discover_facial_cameras', return_value=[camera]), \
                patch.object(runner, 'discover_eye_usb', return_value=[]), \
                patch('sranipal_linux.lip_v4l2.probe_capture_node', return_value=True), \
                patch.object(runner, 'capture', return_value={'capture_passed':True}) as capture, \
                patch('vrcft_eye_trial.ModuleLipTrial') as module, \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(['--run','lip','--rust-facial','--duration','10',
                '--configure-facial-sensor','--enable-facial-stream','--compare-lip-packing','--check-vrcft']), 0)
        kind, cmd = capture.call_args.args
        self.assertEqual(kind, 'lip')
        self.assertEqual(Path(cmd[0]), EXE)
        self.assertIn('--live',cmd)
        self.assertEqual(cmd[cmd.index('--usb-id')+1], '0bb4:0321')
        self.assertEqual(cmd[cmd.index('--camera-id')+1], camera.camera_id)
        self.assertEqual(cmd[cmd.index('--duration')+1], '10')
        self.assertIn('--require-fresh-output', cmd)
        self.assertIn('--configure-facial-sensor', cmd)
        self.assertEqual(cmd[cmd.index('--packing')+1], 'query-uvc')
        for absent in ('--preview','--runtime-ports','--enable-facial-stream','--reconnect'):
            self.assertNotIn(absent,cmd)
        self.assertTrue(capture.call_args.kwargs['rust_facial'])
        self.assertTrue(capture.call_args.kwargs['compare_packing'])
        self.assertIs(capture.call_args.kwargs['module_trial'], module.return_value)

    def test_live_trial_reserves_normal_outputs_before_any_probe_and_preserves_files(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            root = Path(directory)
            frames = {name:root/f'{name}.frame' for name in ('lip', 'lip-v1')}
            for name, path in frames.items():
                path.write_text(name)
            inodes = {name:path.stat().st_ino for name,path in frames.items()}
            with FrameLease(('lip-v1',), preserve_existing=True), patch.object(runner, '_run') as capture, \
                    redirect_stderr(io.StringIO()) as message:
                self.assertEqual(runner.main(['--run','lip','--rust-facial']), 1)
                self.assertIn('Stop the active facial producer', message.getvalue())
                capture.assert_not_called()

            def while_reserved(args, duration):
                for name in frames:
                    with self.assertRaises(FrameWriterBusy):
                        FrameLease((name,), preserve_existing=True)
                return 2

            with patch.object(runner, '_run', side_effect=while_reserved):
                self.assertEqual(runner.main(['--run','lip','--rust-facial']), 2)
            for name, path in frames.items():
                self.assertEqual(path.stat().st_ino, inodes[name])
                self.assertEqual(path.read_text(), name)
            with FrameLease(('lip','lip-v1'), preserve_existing=True):
                pass

    def test_unrelated_modes_are_rejected_before_discovery(self):
        for opts in [('--run','hid'),('--run','eye'),('--run','both'),('--offline',),('--preflight',),()]:
            with self.subTest(mode=opts), patch.object(runner, 'discover_eye_usb') as discover, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                try:
                    runner.main([*opts, '--rust-facial'])
                finally:
                    discover.assert_not_called()

    @unittest.skipUnless(EXE.is_file() and (ROOT/'build/native/libSRanipal.so').is_file(),
                         'Build the Rust facial producer and native SDK first')
    def test_fresh_dual_channel_motion_passes_and_stale_pixels_fail(self):
        first, second = expression_patterns()
        with patch.object(sys, 'path', [str(ROOT/'tools'), *sys.path]), tempfile.TemporaryDirectory() as tmp:
            replay = Path(tmp)/'replay.bin'
            for stale in (False, True):
                with self.subTest(stale=stale):
                    write_replay(replay, [first]*35 + [second]*12 + [first]*12)
                    # capture supplies its own isolated directory to both native processes.
                    cmd = command(replay, tmp, '--require-fresh-output','--replay-fps','45',
                                  '--hold-last-ms', '700' if stale else '0')
                    index = cmd.index('--frame-dir')
                    del cmd[index:index+2]
                    report = runner.capture('lip',cmd,duration=3,rust_facial=True)
                    self.assertEqual(report['input_mode'],'replay')
                    self.assertGreater(report['sdk_getters']['legacy_expression_span'],.01)
                    self.assertGreater(report['sdk_getters']['jaw_open_span'],.01)
                    self.assertGreater(report['publication_rate_hz'],15.)
                    self.assertGreater(report['pixel_changes'],0)
                    self.assertEqual(report['fresh_output_at_end'],not stale)
                    self.assertEqual(report['capture_passed'],not stale,report)

    @unittest.skipUnless(EXE.is_file() and (ROOT/'build/native/libSRanipal.so').is_file()
                         and MODULE.is_file() and MODULE.with_name('libSRanipal.so').is_file()
                         and (APPLICATION/'VRCFaceTracking.ModuleProcess').is_file(),
                         'Build the SDK, Rust facial producer and Linux VRCFT module and install VRCFT')
    def test_checked_module_can_initialize_from_trial_sdk_frames(self):
        first, second = expression_patterns()
        with patch.object(sys, 'path', [str(ROOT/'tools'), *sys.path]), tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'replay.bin'
            write_replay(path, ([first]*40 + [second]*40)*2)
            cmd = command(path, tmp, '--replay-fps','35','--require-fresh-output')
            index = cmd.index('--frame-dir')
            del cmd[index:index+2]
            result = runner.capture('lip',cmd,module_trial=TRIAL.ModuleLipTrial(MODULE,APPLICATION),duration=6,rust_facial=True)
            self.assertTrue(result['capture_passed'],result)
            self.assertGreater(result['vrcft_module']['matching_facial_updates'],10)


if __name__=='__main__':
    unittest.main()
