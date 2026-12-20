"""Exercise the dashboard evaluation page across loss of its registered eye host."""
from concurrent.futures import Future
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from enrolled_sdk import ENROLLED_CONFIG
from sranipal_linux import calibration_dashboard as dashboard
from sranipal_linux.frames import EyeDataV2, publish
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, standalone_host


class DashboardHostRecoveryTests(unittest.TestCase):
    def test_only_a_retired_registration_restarts_and_closing_releases_a_late_success(self):
        api, executor, overlay = Mock(), Mock(), Mock()
        api.Initial.return_value = 0
        api.GetEyeData_v2.side_effect = [13, -2]
        with patch.object(dashboard.C, 'CDLL', return_value=api):
            sdk = dashboard.EyeSDK('test')
        self.assertEqual(sdk.start(), 0)
        def poll(now):
            return sdk.gaze(overlay, executor=executor, clock=lambda: now)

        self.assertIsNone(poll(0))  # No sample yet, registration still works.
        self.assertTrue(sdk.active)
        self.assertIsNone(poll(0))  # Host retired the eye registration.
        self.assertFalse(sdk.active)
        executor.submit.assert_not_called()
        unavailable, recovered = Future(), Future()
        executor.submit.side_effect = [unavailable, recovered]
        self.assertIsNone(poll(0))
        for _ in range(3):
            self.assertIsNone(poll(0.25))
        executor.submit.assert_called_once_with(api.Initial, 2, None)
        unavailable.set_result(1023)
        self.assertIsNone(poll(0.5))
        self.assertIsNone(poll(1.49))
        self.assertEqual(executor.submit.call_count, 1)
        self.assertIsNone(poll(1.5))
        self.assertEqual(executor.submit.call_count, 2)
        recovered.set_result(0)  # Result arrived just as the evaluation page closed.
        sdk.stop()
        self.assertIsNone(poll(100))
        sdk.stop()
        api.Release.assert_called_once_with(2)
        self.assertEqual(executor.submit.call_count, 2)

    @unittest.skipUnless(SDK.is_file() and DEFAULT_HOST.is_file(), 'Build the native SDK and Rust host')
    def test_open_evaluation_follows_a_replacement_host_without_another_click(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            reader = root / 'dashboard'
            reader.mkdir(mode=0o700)
            env = {k:v for k,v in os.environ.items() if not k.startswith('SRANIPAL_')}
            env.update(SRANIPAL_LINUX_FRAME_DIR=str(reader), SRANIPAL_LINUX_HID_NODE='frame',
                       SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG), XDG_RUNTIME_DIR=temp, HOME=temp)
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            sdk = dashboard.EyeSDK(shutil.copy(SDK, root / 'isolated-sdk.so'))

            def start_host(owner, generation, direction):
                frames = root / generation
                owner.enter_context(standalone_host(frames))
                (reader / 'eye.ports').unlink(missing_ok=True)
                os.link(frames / 'eye.ports', reader / 'eye.ports')
                eye = EyeDataV2(frame_sequence=1)
                eye.verbose.combined.eye.direction.x = direction
                eye.verbose.combined.eye.validity = 2
                publish(eye, frames, eye_aux=bytes(eye.verbose))

            original = stack.enter_context(ExitStack())
            start_host(original, 'original', .25)
            seen = []
            def hit(eye):
                seen.append(eye.direction.x)
                return dashboard.TARGETS[0 if eye.direction.x == .25 else 1]

            first_click = True
            deadline = time.monotonic() + 6
            def events():
                nonlocal first_click
                if first_click:
                    first_click = False
                    return [('down',(410,265)), ('up',(410,265))]
                if .75 in seen:
                    return [('quit',None)]
                if seen and not (root / 'replacement').exists():
                    original.close()
                    start_host(stack, 'replacement', .75)
                if time.monotonic() >= deadline:
                    self.fail(f'Dashboard never received replacement gaze. Observed {set(seen)}')
                return []

            overlay = Mock()
            overlay.events.side_effect = events
            overlay.gaze.side_effect = hit
            overlay.visible.return_value = True
            with patch.object(dashboard, '_render', side_effect=lambda *args, **kwargs: args):
                dashboard.run(overlay, sdk, switch=Mock(poll=lambda: True), history=lambda: None)
            self.assertEqual(set(seen), {.25, .75})
            self.assertEqual([c.args[0][2] for c in overlay.texture.call_args_list[1:]], [0, 1])
            self.assertFalse(sdk.active)
            self.assertEqual([p.name for p in reader.iterdir()], ['eye.ports'])
