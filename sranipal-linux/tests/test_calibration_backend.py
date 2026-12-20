"""Test presenter selection without creating an XR instance or a calibration handle."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import platform
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux import calibration_vr_client, gaze_validation
from sranipal_linux.calibration_backend import presentation_backend
from sranipal_linux.openxr_overlay_transport import _helper_command


class BackendSelectionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {
            'HOME': str(self.root), 'XDG_CONFIG_HOME': str(self.root / 'user'),
            'XDG_CONFIG_DIRS': str(self.root / 'system'),
        }, clear=True))

    def manifest(self, path, name=None, library='libopenxr_monado.so'):
        path.parent.mkdir(parents=True, exist_ok=True)
        runtime = {'library_path': library}
        if name is not None:
            runtime['name'] = name
        path.write_text(json.dumps({'runtime': runtime}))
        return path

    def test_loader_file_precedence_and_symlinks(self):
        user = self.root / 'user/openxr/1'
        system = self.root / 'system/openxr/1'
        arch = f'active_runtime.{platform.machine()}.json'
        monado = self.manifest(self.root / 'runtimes/monado.json')
        steamvr = self.manifest(system / arch, 'SteamVR', 'vrclient.so')
        user.mkdir(parents=True)
        (user / 'active_runtime.json').symlink_to(monado)
        self.assertEqual(presentation_backend('auto'), 'openxr')
        (user / arch).symlink_to(steamvr)
        self.assertEqual(presentation_backend('auto'), 'openvr')
        os.environ['XR_RUNTIME_JSON'] = str(monado)
        self.assertEqual(presentation_backend('auto'), 'openxr')
        os.environ['XR_RUNTIME_JSON'] = str(self.root / 'missing')
        self.assertEqual(presentation_backend('auto'), 'openvr')

    def test_installed_runtime_alone_or_invalid_manifest_does_not_select_monado(self):
        path = self.manifest(self.root / 'user/openxr/1/openxr_monado.json')
        self.manifest(self.root / 'system/openxr/1/active_runtime.json', 'SteamVR', 'vrclient.so')
        self.assertEqual(presentation_backend('auto'), 'openvr')
        for text in ('{', 'null', '[]', '{"runtime":{"name":"Monado","library_path":null}}'):
            with self.subTest(text=text):
                path.with_name('active_runtime.json').write_text(text)
                self.assertEqual(presentation_backend('auto'), 'openvr')

    def test_sdk_launch_selects_monado_and_honors_an_explicit_steamvr_override(self):
        os.environ['XR_RUNTIME_JSON'] = str(self.manifest(self.root / 'selected.json', 'Monado', 'custom.so'))
        os.environ['SRANIPAL_LINUX_OPENVR_LIBRARY'] = '/opt/steam/libopenvr_api.so'
        for selected in ('auto', 'openvr'):
            with self.subTest(selected=selected), patch(
                    'sranipal_linux.openxr_calibration_presenter.OpenXRCalibrationPresenter') as openxr, patch.object(
                    calibration_vr_client, 'OpenVRCalibrationPresenter') as openvr, patch.object(
                    calibration_vr_client, 'CalibrationClient') as client, tempfile.TemporaryFile() as receipt:
                if selected == 'openvr':
                    os.environ['SRANIPAL_LINUX_CALIBRATION_BACKEND'] = 'openvr'
                display = (openvr if selected == 'openvr' else openxr).return_value.__enter__.return_value
                display.target_position.side_effect = tuple
                client.return_value.path.is_socket.return_value = False
                with redirect_stderr(StringIO()) as error:
                    result = calibration_vr_client.main(['--from-sdk', f'--sdk-result-fd={os.dup(receipt.fileno())}'])
                self.assertIn('Calibration service socket unavailable', error.getvalue())
                self.assertEqual((result, struct.unpack('<i', receipt.read(4))[0]), (1, 1))
                client.return_value.initial.assert_not_called()
                if selected == 'openvr':
                    openxr.assert_not_called()
                    self.assertEqual(openvr.call_args.args, ('/opt/steam/libopenvr_api.so',))
                else:
                    openvr.assert_not_called()
                    openxr.assert_called_once()

    def test_fixation_cli_shares_detection_and_explicit_overrides(self):
        os.environ['XR_RUNTIME_JSON'] = str(self.manifest(self.root / 'selected.json'))
        for args, expected in (([], 'openxr'), (['--library', 'steam.so'], 'openvr'),
                               (['--backend', 'openvr'], 'openvr')):
            with self.subTest(args=args), patch.object(gaze_validation, 'fixation_presenter') as presenter, patch.object(
                    gaze_validation, 'measure', return_value={'binocular_samples': 1}), \
                    redirect_stderr(StringIO()), redirect_stdout(StringIO()) as output:
                self.assertEqual(gaze_validation.main([*args, '--settle-seconds', '0']), 0)
                self.assertEqual(json.loads(output.getvalue())['presentation_backend'], expected)
                self.assertEqual(presenter.call_args.kwargs.get('backend', 'openvr'), expected)
        with patch.dict(os.environ, SRANIPAL_LINUX_CALIBRATION_BACKEND='openvr'), patch.object(
                gaze_validation, 'fixation_presenter') as presenter, patch.object(
                gaze_validation, 'measure', return_value={'binocular_samples': 1}), \
                redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            self.assertEqual(gaze_validation.main(['--backend', 'openxr', '--openxr-helper', 'my-helper',
                                                   '--settle-seconds', '0']), 0)
            self.assertEqual(presenter.call_args.kwargs, {'backend': 'openxr', 'helper': Path('my-helper')})

    def test_absolute_venv_entrypoint_finds_installed_helper_outside_path(self):
        helper = self.root / 'venv/bin/sranipal-linux-openxr-overlay'
        helper.parent.mkdir(parents=True)
        helper.touch(mode=0o700)
        with patch.object(sys, 'executable', str(helper.with_name('python'))), patch('shutil.which', return_value=None):
            self.assertEqual(_helper_command(None), [str(helper)])
