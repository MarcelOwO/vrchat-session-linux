"""Exercise the standalone dashboard, its consent handoff, and two-hand input."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from sranipal_linux import calibration_dashboard as dashboard
from sranipal_linux.dashboard_session import StandaloneSession, claim_agreement
from sranipal_linux.dashboard_settings import EyeSettings, EyeSettingsState
from sranipal_linux.dashboard_settings_view import CALIBRATE_NOW, CONSENT, LATER
from sranipal_linux.eye_agreement import launch_agreement, run_agreement
from sranipal_linux.frames import EyeDataV2, publish


def center(box):
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def clicks(point, hand=0):
    return [('down', point, hand), ('up', point, hand)]


class StandaloneFlowTests(unittest.TestCase):
    def test_default_sdk_library_uses_checkout_build_or_installed_soname(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            os.environ.pop('SRANIPAL_LINUX_SDK_LIBRARY', None)
            root = Path(tmp)
            build = root / 'build/native/libSRanipal.so'
            build.parent.mkdir(parents=True)
            with patch.object(dashboard, '__file__', str(root/'src/sranipal_linux/calibration_dashboard.py')):
                self.assertEqual(dashboard._default_sdk_library(), 'libSRanipal.so')
                build.touch()
                self.assertEqual(dashboard._default_sdk_library(), str(build))
                with patch.dict(os.environ, SRANIPAL_LINUX_SDK_LIBRARY='my-sdk.so'):
                    self.assertEqual(dashboard._default_sdk_library(), 'my-sdk.so')
            with patch.object(dashboard, '__file__', str(root/'site-packages/sranipal_linux/dashboard.py')):
                self.assertEqual(dashboard._default_sdk_library(), 'libSRanipal.so')

    def test_one_controller_cannot_complete_another_press_and_cancel_is_per_hand(self):
        overlay = Mock()
        consent, later = center(CONSENT), center(LATER)
        for events, selected in (
            ([('down', consent, 0), ('up', consent, 1), ('cancel', None, 0),
              ('up', consent, 0)], False),
            ([('down', consent, 1), ('cancel', None, 0), ('up', consent, 1)], True),
        ):
            with self.subTest(selected=selected), tempfile.TemporaryDirectory() as tmp:
                settings = EyeSettings(Path(tmp) / 'config.ini')
                overlay.events.side_effect = [events, clicks(later)]
                self.assertEqual(run_agreement(overlay, settings, sleep=lambda _: None), 0 if selected else 1034)
                self.assertEqual(settings.read(), EyeSettingsState(1, int(selected), int(selected)))

    def test_checked_calibrate_passes_focus_after_modal_session_teardown(self):
        actions = []
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp):
            settings = EyeSettings(Path(tmp)/'settings.ini')
            def create_overlay(stack, *, agreement, show_dashboard):
                self.assertTrue(agreement)
                stack.callback(actions.append, 'destroy')
                return Mock(events=Mock(side_effect=[clicks(center(CONSENT)), clicks(center(CALIBRATE_NOW))]),
                            show_dashboard=show_dashboard)
            def show_dashboard():
                with ExitStack() as stack:
                    self.assertTrue(claim_agreement(stack))
                    session = StandaloneSession(stack)
                    self.assertTrue(session.offer_panel())
                actions.append('focus')
            with patch('sranipal_linux.openxr_dashboard.OpenXRDashboardOverlay', side_effect=create_overlay):
                self.assertEqual(launch_agreement(settings, '', backend='openxr', show_dashboard=show_dashboard), 0)
            self.assertEqual(actions, ['destroy', 'focus'])

    def test_dashboard_calibration_hides_then_restores_and_close_releases_sdk(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp), ExitStack() as stack:
            session = StandaloneSession(stack)
            overlay, sdk = Mock(), Mock()
            visible = threading.Event()
            visible.set()
            overlay.visible.side_effect = visible.is_set
            overlay.hide.side_effect = visible.clear
            overlay.show.side_effect = lambda *_: visible.set()
            first = True
            visited = []
            def events():
                nonlocal first
                if first:
                    first = False
                    return clicks(center(dashboard.CALIBRATE))
                if not visible.is_set():
                    return []
                if visited and visited[-1] == 'evaluation':
                    return clicks(center(dashboard.EVALUATION_CLOSE))
                if 'evaluation' in visited and visited[-1] == 'landing':
                    return clicks(center(dashboard.CLOSE_PANEL))
                return []
            overlay.events.side_effect = events
            sdk.start.return_value = 0
            def calibrate():
                self.assertFalse(visible.is_set())
                return 0
            sdk.calibrate.side_effect = calibrate
            sdk.gaze.return_value = None
            switch = Mock(child=None)
            switch.poll.return_value = True
            deadline = time.monotonic() + 2
            def sleep(_):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.001)
            with patch.object(dashboard, '_render', side_effect=lambda page, *args, **kwargs: visited.append(page)):
                dashboard.run(overlay, sdk, switch=switch, session=session, sleep=sleep, history=lambda: None)
            self.assertIn('evaluation', visited)
            overlay.hide.assert_called_once()
            overlay.show.assert_called_once_with(dashboard.KEY)
            sdk.calibrate.assert_called_once()
            sdk.stop.assert_called()


@unittest.skipUnless(os.getenv('SRANIPAL_TEST_LIBRARY'), 'Build the native SDK')
class StandaloneProcessTests(unittest.TestCase):
    def test_external_sdk_consent_hands_back_to_existing_dashboard(self):
        root = Path(__file__).resolve().parents[1]
        headers = ('openxr/openxr.h', 'EGL/egl.h', 'GL/gl.h')
        if not shutil.which('cc') or not all((Path('/usr/include') / h).is_file() for h in headers):
            self.skipTest('Install the native OpenXR/EGL/GL build headers')
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            runtime = Path(tmp)
            helper = runtime / 'openxr-test-helper'
            subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', root/'native/openxr_overlay.c',
                            root/'tests/native_openxr_mock.c', '-lm', '-o', helper], check=True)
            library = str(Path(os.environ['SRANIPAL_TEST_LIBRARY']).resolve())
            dashboard_log, agreement_log = runtime/'dashboard', runtime/'agreement'
            sdk_frame_dir = runtime/'frames'
            settings = EyeSettings(runtime/'eye.ini')
            env = {k: v for k, v in os.environ.items() if not k.startswith(('SRANIPAL_LINUX_', 'SRXR_TEST_'))}
            env.update(XDG_RUNTIME_DIR=tmp, XDG_CONFIG_HOME=tmp, HOME=tmp, SRANIPAL_LINUX_FRAME_DIR=str(sdk_frame_dir),
                       SRANIPAL_LINUX_USER_CONFIG=str(settings.path), SRANIPAL_LINUX_OPENXR_HELPER=str(helper),
                       SRANIPAL_LINUX_SDK_LIBRARY=library, SRXR_TEST_LOG=str(dashboard_log),
                       PATH=os.pathsep.join((str(Path(sys.executable).parent), str(root/'.venv/bin'), os.defpath)))
            # Exercise the real automatic backend selection without using a host runtime.
            manifest = runtime/'active_runtime.json'
            manifest.write_text('{"runtime":{"library_path":"libopenxr_monado.so"}}')
            env['XR_RUNTIME_JSON'] = str(manifest)
            cli = [sys.executable, '-m', 'sranipal_linux.calibration_dashboard']
            def spawn(command, **overrides):
                child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                         env={**env, **overrides}, start_new_session=True)
                def cleanup():
                    if child.poll() is None:
                        os.killpg(child.pid, signal.SIGKILL)
                    child.communicate(timeout=5)
                stack.callback(cleanup)
                return child

            def wait_for(where, predicate, description):
                until = time.monotonic() + 6
                while time.monotonic() < until:
                    if where.exists() and predicate(where.read_text().splitlines()):
                        return
                    time.sleep(.005)
                self.fail(f'{description}: {where.read_text()[-2000:] if where.exists() else "no log"}')

            def pointer(log, generation, point, pressed, *, agreement=False):
                scale = (.8 if agreement else dashboard.OVERLAY_WIDTH_METERS) / dashboard.WIDTH
                x = (point[0] - dashboard.WIDTH/2) * scale
                y = (dashboard.HEIGHT/2 - point[1]) * scale - (.2 if agreement else 0.)
                swap = log.with_suffix('.next')
                swap.write_text(f'{generation} 1 1 {pressed} {x} {y} 0 0 0 0')
                swap.replace(log.with_suffix('.input'))
                wait_for(log, lambda records: f'sync {generation}' in records, 'controller state not consumed')

            def layers(records):
                return [int(row.split()[1]) for row in records if row.startswith('layers ')]

            dashboard_process = spawn(cli)
            wait_for(dashboard_log, lambda records: 1 in layers(records), 'dashboard did not show')
            pointer(dashboard_log, 1, center(dashboard.CLOSE_PANEL), 0)
            # A second launch focuses the same process and does not create a second session.
            second = spawn(cli)
            self.assertEqual(second.communicate(timeout=5), ('', ''))
            self.assertEqual(second.returncode, 0)
            self.assertEqual(dashboard_log.read_text().count('create-action-set\n'), 1)

            # Call the public native SDK from an independent app, which spawns the real prompt.
            client = "import ctypes as c,os;print(c.CDLL(os.environ['SRANIPAL_LINUX_SDK_LIBRARY']).Initial(0,None))"
            sdk = spawn([sys.executable, '-c', client], SRXR_TEST_LOG=str(agreement_log))
            wait_for(agreement_log, lambda records: 2 in layers(records), 'consent did not show')
            self.assertEqual(layers(dashboard_log.read_text().splitlines())[-1], 0)
            for gen, (point, pressed) in enumerate([(CONSENT, 0), (CONSENT, 1), (CONSENT, 0),
                                                    (LATER, 1), (LATER, 0)], 1):
                if gen == 4:
                    publish(EyeDataV2(), sdk_frame_dir)
                pointer(agreement_log, gen, center(point), pressed, agreement=True)
            self.assertEqual(sdk.communicate(timeout=5), ('0\n', ''))
            self.assertEqual(settings.read(), EyeSettingsState(1, 1, 1))
            wait_for(dashboard_log, lambda records: layers(records)[-1] > 0, 'dashboard did not regain focus')
            self.assertEqual(agreement_log.read_text().count('destroy-session\n'), 1)
            for gen, pressed in enumerate((0, 1, 0), 2):
                pointer(dashboard_log, gen, center(dashboard.CLOSE_PANEL), pressed)
            self.assertEqual(dashboard_process.communicate(timeout=5), ('', ''))
            self.assertEqual(dashboard_process.returncode, 0)
            self.assertEqual(dashboard_log.read_text().count('destroy-session\n'), 1)
