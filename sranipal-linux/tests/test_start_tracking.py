import contextlib
import io
from pathlib import Path
from sranipal_linux.model_assets import asset_root
import runpy
import signal
import subprocess
import unittest
from unittest.mock import Mock, patch


class StartTrackingTests(unittest.TestCase):
    def run_launcher(self, children, *, stop_after_sleep=True, arguments=()):
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'start-tracking'))
        handlers = {}

        def sleep(_):
            # A live peer must survive the other child's failure until Ctrl+C.
            for child in children:
                if isinstance(child, Mock):
                    child.send_signal.assert_not_called()
            if stop_after_sleep:
                handlers[signal.SIGINT](signal.SIGINT, None)

        with patch.object(signal, 'signal', side_effect=lambda sig, handler: handlers.update({sig: handler})), \
                patch.object(subprocess, 'Popen', side_effect=children) as popen, \
                patch('time.sleep', side_effect=sleep), \
                patch('sys.argv', ['start-tracking', *arguments]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = launcher['main']()
            self.launch_calls = popen.call_args_list
            return result

    def test_camera_mode_selects_full_hosted_pipeline_without_binary_fallback(self):
        from sranipal_linux.eye_service_cli import parser as eye_parser
        facial_commands = []
        for arguments in (('--eye-images',), ()):
            children = [Mock(), Mock()]
            for child in children:
                child.poll.return_value = None
                child.wait.return_value = 0
            self.assertEqual(self.run_launcher(children, arguments=arguments), 0)
            eye_command = self.launch_calls[0].args[0]
            self.assertEqual(eye_command[1:3], ['-m', 'sranipal_linux.eye_service_cli'])
            args = eye_parser().parse_args(eye_command[3:])
            self.assertEqual(args.association, 'htc-buffer' if arguments else 'wearable-only')
            self.assertFalse(args.allow_wearable_fallback)
            self.assertEqual(args.runtime_ports, [0, 0])
            self.assertTrue(args.serve_before_eye)
            self.assertEqual(args.startup_calibration, 'off')
            self.assertEqual(args.diagnostics, bool(arguments))
            self.assertIsNone(args.duration)
            self.assertIsNone(args.runtime_registry)
            self.assertIsNone(args.runtime_callbacks)
            facial_commands.append(self.launch_calls[1].args[0])
        self.assertEqual(*facial_commands)

    def test_wearable_fallback_reaches_the_camera_eye_service(self):
        from sranipal_linux.eye_service_cli import parser
        children = [Mock(), Mock()]
        for child in children:
            child.poll.return_value = None
            child.wait.return_value = 0

        self.assertEqual(self.run_launcher(
            children, arguments=('--rust-eye-prediction', '--allow-wearable-fallback')), 0)
        eye, face = (call.args[0] for call in self.launch_calls)
        args = parser().parse_args(eye[3:])
        self.assertTrue(args.allow_wearable_fallback)
        self.assertTrue(args.rust_eye_prediction)
        self.assertEqual(args.association, 'htc-buffer')
        self.assertNotIn('--allow-wearable-fallback', face)

    def test_explicit_calibration_restore_selects_the_saved_tracker_profile(self):
        from sranipal_linux.eye_service_cli import parser as eye_parser
        for mode in ([], ['--eye-images']):
            with self.subTest(mode=mode):
                children = [Mock(), Mock()]
                for child in children:
                    child.poll.return_value = None
                    child.wait.return_value = 0
                self.assertEqual(self.run_launcher(children, arguments=[*mode, '--restore-calibration']), 0)
                eye, face = (call.args[0] for call in self.launch_calls)
                self.assertEqual(eye.count('--startup-calibration'), 1)
                self.assertEqual(eye_parser().parse_args(eye[3:]).startup_calibration, 'saved-profile')
                self.assertNotIn('--startup-calibration', face)

    def test_facial_diagnostics_reaches_only_the_selected_facial_service(self):
        from sranipal_linux.lip_service_cli import parser as lip_parser
        for rust in (False, True):
            for diagnostics in (False, True):
                with self.subTest(rust=rust, diagnostics=diagnostics):
                    arguments = (['--rust-facial'] if rust else []) + (['--facial-diagnostics'] if diagnostics else [])
                    children = [Mock(), Mock()]
                    for child in children:
                        child.poll.return_value = None
                        child.wait.return_value = 0
                    self.assertEqual(self.run_launcher(children, arguments=arguments), 0)
                    eye, face = (call.args[0] for call in self.launch_calls)
                    self.assertNotIn('--diagnostics', eye)
                    self.assertEqual(face.count('--diagnostics'), int(diagnostics))
                    if rust:
                        self.assertEqual(Path(face[0]).name, 'sranipal-facial')
                    else:
                        self.assertEqual(lip_parser().parse_args(face[3:]).diagnostics, diagnostics)

    def test_help_and_invalid_options_do_not_start_devices(self):
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'start-tracking'))
        for option, expected in (('--help', 0), ('--unknown', 2), ('--allow-wearable-fallback', 2)):
            with patch('sys.argv', ['start-tracking', option]), \
                    patch.object(subprocess, 'Popen') as popen, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    launcher['main']()
                self.assertEqual(caught.exception.code, expected)
                popen.assert_not_called()

    def test_rust_eye_prediction_enables_camera_input_and_reaches_only_the_eye_host(self):
        from sranipal_linux.eye_service_cli import parser as eye_parser
        for args in [('--rust-eye-prediction',), ('--eye-images', '--rust-eye-prediction', '--rust-facial')]:
            with self.subTest(args=args):
                children = [Mock(), Mock()]
                for child in children:
                    child.poll.return_value = None
                    child.wait.return_value = 0
                self.assertEqual(self.run_launcher(children, arguments=args), 0)
                eye, facial = (call.args[0] for call in self.launch_calls)
                options = eye_parser().parse_args(eye[3:])
                self.assertEqual(options.association, 'htc-buffer')
                self.assertTrue(options.rust_eye_prediction and options.diagnostics)
                self.assertEqual(options.runtime_ports, [0, 0])
                self.assertNotIn('--rust-eye-prediction', facial)

    def test_rust_registry_and_callbacks_reach_the_combined_host(self):
        from sranipal_linux.eye_service_cli import parser
        children = [Mock(), Mock()]
        for child in children:
            child.poll.return_value = None
            child.wait.return_value = 0
        self.assertEqual(self.run_launcher(children, arguments=('--rust-runtime-registry', '--rust-callbacks')), 0)
        eye, face = (call.args[0] for call in self.launch_calls)
        args = parser().parse_args(eye[3:])
        self.assertEqual((args.runtime_registry, args.runtime_callbacks), ('rust', 'rust'))
        self.assertNotIn('--runtime-callbacks', face)
        self.assertNotIn('--runtime-registry', face)

    def test_rust_host_selects_all_sdk_paths_and_preserves_the_tracker_mode(self):
        from sranipal_linux.eye_service_cli import parser
        children = [Mock(), Mock()]
        for child in children:
            child.poll.return_value = None
            child.wait.return_value = 0
        self.assertEqual(self.run_launcher(children, arguments=('--rust-host',)), 0)
        eye, face = (call.args[0] for call in self.launch_calls)
        args = parser().parse_args(eye[3:])
        self.assertEqual((args.runtime_registry, args.runtime_callbacks, args.runtime_outputs, args.runtime_control,
                          args.runtime_transport), ('rust', 'rust', 'rust', 'rust', 'rust'))
        self.assertEqual(args.association, 'wearable-only')
        self.assertNotIn('--runtime-outputs', face)
        self.assertNotIn('--runtime-control', face)
        self.assertNotIn('--runtime-transport', face)

    def test_unavailable_registry_is_reported_before_opening_either_device(self):
        import os
        from sranipal_linux import eye_service_cli, lip_service_cli
        from test_eye_service_cli import CliTests
        from test_lip_service_cli import LipServiceCliTests

        eye, lip = CliTests().args(), LipServiceCliTests().args()
        eye.runtime_ports = lip.runtime_ports = (0, 0)
        eye.runtime_registry = 'rust'
        open_device = Mock(side_effect=AssertionError('attempted capture'))
        with patch.dict(os.environ, SRANIPAL_LINUX_RUST_LIBRARY='/missing-sranipal-registry-library',
                        SRANIPAL_LINUX_RUNTIME_REGISTRY='rust'):
            with self.assertRaisesRegex(RuntimeError, 'Rust ViveSR module registry'):
                eye_service_cli.run(eye, transport_factory=open_device)
            with self.assertRaisesRegex(RuntimeError, 'Rust ViveSR module registry'):
                lip_service_cli.run(lip, discover=open_device)
        with patch.dict(os.environ, SRANIPAL_LINUX_RUST_LIBRARY='/missing-sranipal-callback-library',
                        SRANIPAL_LINUX_RUNTIME_REGISTRY='python', SRANIPAL_LINUX_CALLBACKS='rust'):
            eye.runtime_registry = 'python'
            eye.runtime_callbacks = 'rust'
            with self.assertRaisesRegex(RuntimeError, 'callback'):
                eye_service_cli.run(eye, transport_factory=open_device)
            with self.assertRaisesRegex(RuntimeError, 'callback'):
                lip_service_cli.run(lip, discover=open_device)
        with patch.dict(os.environ, SRANIPAL_LINUX_RUST_LIBRARY='/missing-sdk-outputs',
                        SRANIPAL_LINUX_RUNTIME_REGISTRY='python', SRANIPAL_LINUX_CALLBACKS='python',
                        SRANIPAL_LINUX_SDK_OUTPUTS='rust'):
            eye.runtime_callbacks = 'python'
            eye.runtime_outputs = 'rust'
            with self.assertRaisesRegex(RuntimeError, 'Rust SDK polling'):
                eye_service_cli.run(eye, transport_factory=open_device)
            with self.assertRaisesRegex(RuntimeError, 'Rust SDK polling'):
                lip_service_cli.run(lip, discover=open_device)
        with patch.dict(os.environ, SRANIPAL_LINUX_RUST_LIBRARY='/missing-sdk-control',
                        SRANIPAL_LINUX_RUNTIME_REGISTRY='python', SRANIPAL_LINUX_CALLBACKS='python',
                        SRANIPAL_LINUX_SDK_OUTPUTS='python', SRANIPAL_LINUX_SDK_CONTROL='rust'):
            eye.runtime_outputs = 'python'
            eye.runtime_control = 'rust'
            with self.assertRaisesRegex(RuntimeError, 'Rust SDK control'):
                eye_service_cli.run(eye, transport_factory=open_device)
            with self.assertRaisesRegex(RuntimeError, 'Rust SDK control'):
                lip_service_cli.run(lip, discover=open_device)
        with patch.dict(os.environ, SRANIPAL_LINUX_RUST_LIBRARY='/missing-sdk-transport',
                        SRANIPAL_LINUX_RUNTIME_REGISTRY='python', SRANIPAL_LINUX_CALLBACKS='python',
                        SRANIPAL_LINUX_SDK_OUTPUTS='python', SRANIPAL_LINUX_SDK_CONTROL='python',
                        SRANIPAL_LINUX_SDK_TRANSPORT='rust'):
            eye.runtime_control = 'python'
            eye.runtime_transport = 'rust'
            with self.assertRaisesRegex(RuntimeError, 'Rust SDK transport'):
                eye_service_cli.run(eye, transport_factory=open_device)
            with self.assertRaisesRegex(RuntimeError, 'Rust SDK transport'):
                lip_service_cli.run(lip, discover=open_device)
        open_device.assert_not_called()

    def test_rust_facial_child_uses_the_same_eye_host_and_cleans_up_on_interrupt(self):
        root = Path(__file__).resolve().parents[1]
        for eye_options in [(), ('--eye-images',)]:
            with self.subTest(eye_options=eye_options):
                calls = []
                for facial_options in [(), ('--rust-facial',)]:
                    children = [Mock(), Mock()]
                    for child in children:
                        child.poll.return_value = None
                        child.wait.return_value = 0
                    self.assertEqual(self.run_launcher(children, arguments=(*eye_options, *facial_options)), 0)
                    for child in children:
                        child.send_signal.assert_called_once_with(signal.SIGINT)
                        child.wait.assert_called_once_with(timeout=10)
                    calls.append(self.launch_calls)
                standard, native = calls
                self.assertEqual(standard[0], native[0])
                self.assertEqual(standard[1].args[0][1:3], ['-m', 'sranipal_linux.lip_service_cli'])
                self.assertIn('--wait-for-first-camera', standard[1].args[0])
                self.assertEqual(native[1].args[0], [
                    root/'rust/target/release/sranipal-facial', '--live', '--assets',
                    asset_root(), '--usb-id', '0bb4:0321', '--device-wait', '10',
                    '--wait-for-first-camera', '--configure-facial-sensor', '--packing', 'query-uvc', '--version', 'both',
                    '--timestamp', 'host', '--reconnect', '--hosted-input',
                ])
                self.assertEqual(native[1].kwargs, standard[1].kwargs)

    def test_missing_rust_executable_preserves_running_eye_service(self):
        live = Mock()
        live.poll.return_value = None
        live.wait.return_value = 0
        self.assertEqual(self.run_launcher([live, FileNotFoundError()], arguments=('--rust-facial',)), 1)
        live.send_signal.assert_called_once_with(signal.SIGINT)
        live.wait.assert_called_once_with(timeout=10)

    def test_failed_channel_preserves_live_peer_until_interrupt(self):
        for failed_index in (0, 1):
            with self.subTest(failed_index=failed_index):
                live = Mock()
                live.poll.return_value = None
                live.wait.return_value = 0
                failed = Mock()
                failed.poll.return_value = 1
                children = [live, live]
                children[failed_index] = failed
                self.assertEqual(self.run_launcher(children, arguments=('--eye-images',)), 1)
                live.send_signal.assert_called_once_with(signal.SIGINT)
                live.wait.assert_called_once_with(timeout=10)
                failed.send_signal.assert_not_called()

    def test_failed_spawn_preserves_live_peer(self):
        live = Mock()
        live.poll.return_value = None
        live.wait.return_value = 0
        self.assertEqual(self.run_launcher([OSError('missing executable'), live]), 1)
        live.send_signal.assert_called_once_with(signal.SIGINT)

    def test_both_children_failed_exits(self):
        children = [Mock(), Mock()]
        for child in children:
            child.poll.return_value = 1
        self.assertEqual(self.run_launcher(children, stop_after_sleep=False), 1)
