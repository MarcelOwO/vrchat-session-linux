import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sranipal_linux import calibration_dashboard as dashboard
from sranipal_linux.dashboard_settings import EyeSettings, EyeSettingsState
from sranipal_linux.dashboard_settings_view import (
    CALIBRATE_NOW, CONSENT, HTC_EYE_TRACKING_URL, LATER, LEARN_MORE, TOGGLE,
)
from sranipal_linux.eye_agreement import launch_agreement, run_agreement


def click(box):
    left, top, right, bottom = box
    point = ((left + right) / 2, (top + bottom) / 2)
    return [('down', point), ('up', point)]


class AgreementFlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = EyeSettings(Path(directory.name) / 'eye.ini')
        self.overlay = Mock()

    def run_events(self, *batches, browser=None):
        self.overlay.events.side_effect = batches
        return run_agreement(self.overlay, self.settings, open_url=browser, sleep=lambda _: None)

    def test_unchecked_or_abandoned_clicks_never_grant_agreement(self):
        down, up = click(CONSENT)
        status = self.run_events(click(CALIBRATE_NOW), [down, ('hidden', None), up],
                                 [down, click(LATER)[1]], click(LATER))
        self.assertEqual(status, 1034)
        self.assertEqual(self.settings.read(), EyeSettingsState(1, 0, 0))
        self.overlay.show_dashboard.assert_not_called()

    def test_checked_later_and_calibrate_save_same_choice(self):
        for action in (LATER, CALIBRATE_NOW):
            with self.subTest(action=action):
                self.overlay.reset_mock()
                self.assertEqual(self.run_events(click(CONSENT), click(action)), 0)
                self.assertEqual(self.settings.read(), EyeSettingsState(1, 1, 1))
                self.assertEqual(self.overlay.show_dashboard.call_count, int(action == CALIBRATE_NOW))

    def test_opening_information_or_closing_leaves_settings_untouched(self):
        browser = Mock(return_value=True)
        self.assertEqual(self.run_events(click(LEARN_MORE) * 3, click(CONSENT), [('quit', None)],
                                         browser=browser), 1034)
        self.assertEqual([call.args for call in browser.call_args_list], [(HTC_EYE_TRACKING_URL,)] * 2)
        self.assertFalse(self.settings.path.exists())

    def test_failed_save_keeps_prompt_open_and_retries_on_user_click(self):
        update = self.settings.update
        with patch.object(self.settings, 'update', side_effect=[OSError('read-only'), EyeSettingsState(1, 1, 1)]) as write:
            self.assertEqual(self.run_events(click(CONSENT), click(LATER), click(LATER)), 0)
        self.assertEqual(write.call_count, 2)
        self.assertFalse(self.settings.path.exists())
        self.assertEqual(update(read_eula=True), EyeSettingsState(1, 0, 0))

    def test_accepted_agreement_returns_before_opening_vr(self):
        self.settings.update(accepted=True)
        with patch.dict(os.environ, XDG_RUNTIME_DIR='/no/such/runtime'):
            self.assertEqual(launch_agreement(self.settings, '/no/such/runtime/library'), 0)

    def test_dashboard_switch_uses_current_ini_and_only_starts_one_dialog(self):
        process = Mock()
        process.poll.return_value = None
        launch = Mock(return_value=process)
        switch = dashboard.EyeTrackingSwitch(self.settings, launch)
        self.assertFalse(switch.poll())
        self.assertFalse(switch.click())
        self.assertFalse(switch.click())
        launch.assert_called_once_with()
        self.assertFalse(self.settings.path.exists())
        process.poll.return_value = 1034 & 255
        self.assertFalse(switch.poll())
        self.settings.path.write_text('[UserConfig]\nAcceptEULA=2\nEnableEyeTracking=0\n')
        self.assertTrue(switch.click())
        self.assertEqual(self.settings.read(), EyeSettingsState(0, 2, 1))
        self.assertFalse(switch.click())
        launch.assert_called_once_with()

    def test_dashboard_cannot_start_tracking_while_disabled(self):
        sdk, launch = Mock(), Mock()
        self.overlay.events.side_effect = [click(dashboard.CALIBRATE), click(dashboard.TEST),
                                           click(TOGGLE), [('quit', None)]]
        self.overlay.visible.return_value = True
        switch = dashboard.EyeTrackingSwitch(self.settings, launch)
        dashboard.run(self.overlay, sdk, switch=switch, history=lambda: None, sleep=lambda _: None)
        launch.assert_called_once_with()
        sdk.start.assert_not_called()
        sdk.calibrate.assert_not_called()
        self.assertFalse(self.settings.path.exists())
