from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

from sranipal_linux.calibration_client import CalibrationReadUnavailable, CalibrationResult
from sranipal_linux.calibration_sequence import SequenceState
from sranipal_linux import calibration_vr_client as vr
from sranipal_linux.calibration_visuals import CalibrationPresentationError


class Device:
    def __init__(self, delayed=None, replies=None):
        self.commands = []
        self.events = []
        self.delayed = delayed
        self.replies = replies or {}
        self.reads = 0
        self.pending = False
        self.releases = []

    def initial(self):
        return 42

    def release(self, handle):
        self.releases.append(handle)

    def send(self, handle, command, payload=None):
        if self.pending:
            raise AssertionError('A command was submitted before resolving the previous one')
        self.commands.append(command)
        self.events.append(('send', command))
        self.reads = 0
        self.pending = True
        return len(self.commands)

    def result(self, handle):
        command = self.commands[-1]
        self.reads += 1
        if command == self.delayed and self.reads == 1:
            self.events.append(('pending', command))
            return None
        response = self.replies.get(command, (0, 0, 'acknowledged'))
        if callable(response):
            response = response(self)
        if isinstance(response, Exception):
            raise response
        if response is None:
            return None
        self.pending = False
        self.events.append(('result', command))
        return CalibrationResult(*response, len(self.commands))


class Display:
    def __init__(self, device, *, before_start=False, idle=False, error=CalibrationPresentationError):
        self.device = device
        self.before_start = before_start
        self.idle = idle
        self.error = error
        self.lost = False
        self.loss_checks = 0
        self.presented = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def watch_dashboard(self):
        pass

    def begin_running_hint(self):
        pass

    def target_position(self, point):
        return point

    def check_dashboard(self):
        pending_loss = (self.device.commands and self.device.commands[-1] == self.device.delayed
                        and self.device.reads >= 1)
        if self.lost or self.before_start or (self.idle and self.presented) or pending_loss:
            self.lost = True
            self.loss_checks += 1
            self.device.events.append(('display-lost',))
            raise self.error('overlay helper exited')

    def present(self, point, index, total):
        if self.lost:
            raise AssertionError('A target was presented after display loss')
        self.presented.append(index)

    def clear(self):
        if self.lost:
            raise self.error('overlay helper exited while hiding')


class PresentationLossTests(unittest.TestCase):
    targets = ((0, 0, 1), (.1, 0, 1))

    def run_sequence(self, device, display, **kwargs):
        now = [0.]
        return vr.run(device, 42, self.targets, display, automatic=True,
                      ipd_meters=.064, clear_before_collect=True, timeout=.15,
                      clock=lambda: now[0], sleep=lambda dt: now.__setitem__(0, now[0]+dt),
                      input_fn=self.fail, output=StringIO(), **kwargs)

    def test_loss_before_start_sends_nothing(self):
        for error in (CalibrationPresentationError, OSError):
            device = Device()
            with self.subTest(error=error), self.assertRaises(vr.CalibrationPresentationCancelled):
                self.run_sequence(device, Display(device, before_start=True, error=error))
            self.assertEqual(device.commands, [])

    def test_pending_command_resolves_before_one_stop_and_no_further_targets(self):
        expected = {7: [7], 8: [7, 8, 12], 9: [7, 8, 9, 12],
                    10: [7, 8, 9, 10, 12], 11: [7, 8, 9, 10, 10, 11, 12]}
        for command, commands in expected.items():
            for error in (CalibrationPresentationError, OSError):
                device = Device(delayed=command)
                display = Display(device, error=error)
                with self.subTest(command=command, error=error), self.assertRaises(
                        vr.CalibrationPresentationCancelled) as caught:
                    self.run_sequence(device, display)
                self.assertEqual(device.commands, commands)
                self.assertEqual(display.loss_checks, 1)
                self.assertIsNone(caught.exception.sdk_status)
                if command != 7:
                    self.assertLess(device.events.index(('result', command)),
                                    device.events.index(('send', 12)))
                self.assertEqual(display.presented, [] if command in (7, 8, 9) else
                                 [0] if command == 10 else [0, 1])

    def test_pending_read_failure_is_retried_without_resending_command(self):
        def interrupted(device):
            return CalibrationReadUnavailable('socket interrupted') if device.reads == 2 else (0, 0, 'acknowledged')
        device = Device(delayed=10, replies={10: interrupted})
        display = Display(device)
        with self.assertRaises(vr.CalibrationPresentationCancelled):
            self.run_sequence(device, display)
        self.assertEqual(device.commands, [7, 8, 9, 10, 12])
        self.assertEqual(display.loss_checks, 1)

    def test_rejected_start_and_lens_setup_preserve_device_error_without_stop(self):
        for command in (7, 8):
            device = Device(delayed=command, replies={command: (17, 1026, 'acknowledged')})
            with self.subTest(command=command), self.assertRaises(vr.CalibrationStartupRejected) as caught:
                self.run_sequence(device, Display(device))
            self.assertEqual(caught.exception.sdk_status, 1026)
            self.assertEqual(device.commands, [7] if command == 7 else [7, 8])

    def test_unknown_pending_outcome_never_sends_stop(self):
        for command in (7, 8, 9, 10, 11):
            for response in (None, (None, None, 'uncertain'), (0, None, 'acknowledged')):
                device = Device(delayed=command, replies={command: response})
                with self.subTest(command=command, response=response), self.assertRaises((RuntimeError, TimeoutError)) as caught:
                    self.run_sequence(device, Display(device))
                self.assertNotIsInstance(caught.exception, vr.CalibrationCancelled)
                self.assertNotIn(12, device.commands)
                self.assertEqual(device.commands[-1], command)

    def test_stop_failure_never_reports_safe_cancellation_or_retries_stop(self):
        for response in (None, (17, 1026, 'acknowledged'), (None, None, 'uncertain'),
                         (0, None, 'acknowledged')):
            device = Device(delayed=10, replies={12: response})
            with self.subTest(response=response), self.assertRaises((RuntimeError, TimeoutError)) as caught:
                self.run_sequence(device, Display(device))
            self.assertNotIsInstance(caught.exception, vr.CalibrationCancelled)
            self.assertEqual(device.commands, [7, 8, 9, 10, 12])

    def test_acknowledged_active_rejection_is_preserved_after_stop(self):
        for command in (9, 10, 11):
            for outcome in ('acknowledged', 'rejected'):
                device = Device(delayed=command, replies={command: (17, 1026, outcome)})
                with self.subTest(command=command, outcome=outcome), self.assertRaises(
                        vr.CalibrationPresentationCancelled) as caught:
                    self.run_sequence(device, Display(device))
                self.assertEqual(caught.exception.sdk_status, 1026)
                self.assertIn('command rejected (device 17, SDK 1026)', str(caught.exception))
                self.assertEqual(device.commands[-2:], [command, 12])
                self.assertEqual(device.commands.count(12), 1)

    def test_loss_during_final_stop_preserves_acknowledged_completion(self):
        device = Device(delayed=12)
        sequence = self.run_sequence(device, Display(device))
        self.assertEqual(sequence.state, SequenceState.COMPLETE)
        self.assertEqual(device.commands, [7, 8, 9, 10, 10, 11, 12])

    def test_loss_while_target_ready_stops_before_collecting(self):
        device = Device()
        with self.assertRaises(vr.CalibrationPresentationCancelled):
            self.run_sequence(device, Display(device, idle=True))
        self.assertEqual(device.commands, [7, 8, 9, 12])

    def test_presenter_preserves_stop_status_and_uses_only_guarded_release_for_its_handle(self):
        from sranipal_linux.calibration_client import CalibrationRejected
        from sranipal_linux.tobii_status import PROTOCOL_STATE_ERROR

        for new_handle in (False, True):
            with self.subTest(new_handle=new_handle):
                device = Device(replies={12: (PROTOCOL_STATE_ERROR, 1026, 'acknowledged')})
                args = ['--backend', 'openvr', '--library', 'fixture', '--automatic',
                        '--target-profile', 'windows-five', '--frame', 'headset',
                        '--no-fit-guide', '--no-set-ipd', '--no-clear-before-collect',
                        *(['--new-handle'] if new_handle else ['--handle', '42'])]
                with patch.dict('os.environ', SRANIPAL_LINUX_CALIBRATION_ARGS=json.dumps(args)), patch.object(
                        vr, 'CalibrationClient', return_value=device), patch.object(
                        vr, 'OpenVRCalibrationPresenter', return_value=Display(device)), patch.object(
                        device, 'release_after_inactive_stop', create=True,
                        side_effect=CalibrationRejected(1)) as guarded, patch.object(
                        vr, '_finish_calibration') as finish, redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(vr.main(['--from-sdk']), 1026)
                if new_handle:
                    guarded.assert_called_once_with(42, len(device.commands))
                else:
                    guarded.assert_not_called()
                self.assertEqual(device.releases, [])
                self.assertEqual(device.commands.count(12), 1)
                self.assertFalse(finish.call_args.kwargs['success'])

    def test_cli_releases_only_owned_handle_after_confirmed_cancel(self):
        for new_handle in (False, True):
            for stop_response in ((0, 0, 'acknowledged'), (0, None, 'acknowledged')):
                device = Device(delayed=8, replies={12: stop_response})
                display = Display(device)
                args = ['--backend', 'openvr', '--library', 'simulated', '--automatic',
                        '--target-profile', 'windows-five', '--frame', 'headset',
                        '--no-fit-guide', '--no-set-ipd', '--no-clear-before-collect',
                        *(['--new-handle'] if new_handle else ['--handle', '42'])]
                with self.subTest(new=new_handle, stop=stop_response), patch.object(
                        vr, 'CalibrationClient', return_value=device), patch.object(
                        vr, 'OpenVRCalibrationPresenter', return_value=display), patch.object(
                        vr, '_finish_calibration') as finish, redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(vr.main(args), 1)
                self.assertEqual(device.commands, [8, 12])
                self.assertEqual(device.releases, [42] if new_handle and stop_response[1] == 0 else [])
                finish.assert_not_called()
