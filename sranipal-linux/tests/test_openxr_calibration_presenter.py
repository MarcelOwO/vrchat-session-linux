import ctypes as C
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import math
import os
import struct
import unittest
from unittest.mock import patch

from sranipal_linux.openxr_calibration_presenter import OpenXRCalibrationPresenter
from sranipal_linux.openxr_overlay_transport import OpenXROverlayError


class Transport:
    def __init__(self):
        self.calls = []
        self.closed = False
        self.next_handle = 1
        self.ipd = struct.pack('<f', .064)
        self.failure = None

    def request(self, opcode, handle=0, payload=b''):
        self.check_alive()
        self.calls.append((opcode, handle, payload))
        if self.failure == opcode:
            raise OpenXROverlayError('simulated operation failure')
        if opcode == 1:
            handle = self.next_handle
            self.next_handle += 1
            return struct.pack('<I', handle)
        if opcode == 8:
            if isinstance(self.ipd, Exception):
                raise self.ipd
            return self.ipd
        return b''

    def check_alive(self):
        if self.closed:
            raise OpenXROverlayError('renderer exited')

    def close(self):
        self.closed = True


class OpenXRPresenterTests(unittest.TestCase):
    mapping = ((1,0,0,0), (0,1,0,0), (0,0,-1,0))

    def test_targets_and_finish_images_reach_headset_overlay_transport(self):
        transport = Transport()
        with OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport) as presenter:
            presenter.present((.1,.2,1), 0, 5)
            position = next(c for c in transport.calls if c[0] == 4)
            for actual, expected in zip(struct.unpack('<3f', position[2]), (.1,.2,-1)):
                self.assertAlmostEqual(actual, expected)
            self.assertEqual(transport.calls[-1], (5,1,b''))
            self.assertAlmostEqual(presenter.read_ipd().selected_meters(), .064)
            presenter.wait = lambda seconds: None
            presenter.show_result(True)
            upload = [c for c in transport.calls if c[0] == 7][-1]
            width, height = struct.unpack_from('<II', upload[2])
            self.assertEqual((width,height), (658,519))
            self.assertEqual(len(upload[2]), 8+width*height*4)
            self.assertEqual(upload[2][8:12], bytes(4))  # Transparent top-left background.
        self.assertTrue(transport.closed)
        self.assertEqual(transport.calls[-1], (2,1,b''))

    def test_hint_uses_separate_overlay_and_both_are_destroyed(self):
        transport = Transport()
        with OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport) as presenter:
            presenter.begin_running_hint()
            self.assertEqual(transport.calls[-1], (5,2,b''))
            presenter.present((0,0,1), 0, 5)
            self.assertEqual(transport.calls[-1], (5,1,b''))
        self.assertEqual([c[:2] for c in transport.calls if c[0] == 2], [(2,2), (2,1)])

    def test_frame_and_startup_errors_leave_no_owned_renderer(self):
        with patch('sranipal_linux.openxr_calibration_presenter.OpenXROverlayTransport') as factory:
            with self.assertRaisesRegex(ValueError, 'headset-relative'):
                OpenXRCalibrationPresenter(coordinate_map=self.mapping, frame='standing')
            factory.assert_not_called()
        for failure in (1,3,7):
            with self.subTest(failure=failure):
                transport = Transport()
                transport.failure = failure
                with self.assertRaises(OpenXROverlayError):
                    OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport)
                self.assertTrue(transport.closed)

    def test_only_explicit_unavailable_ipd_uses_reference_fallback(self):
        transport = Transport()
        with OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport) as presenter:
            transport.ipd = OpenXROverlayError('views unavailable', status=2)
            reading = presenter.read_ipd()
            self.assertFalse(reading.system_available)
            self.assertAlmostEqual(reading.selected_meters(), .063)
            for payload in (b'', struct.pack('<f', 0), struct.pack('<f', math.nan),
                            OpenXROverlayError('renderer failed', status=1)):
                with self.subTest(payload=payload):
                    transport.ipd = payload
                    with self.assertRaises(OpenXROverlayError):
                        presenter.read_ipd()
        with self.assertRaises(OpenXROverlayError):
            presenter.dashboard_visible()

    def test_renderer_loss_is_detected_while_waiting_for_wearer(self):
        transport = Transport()
        presenter = OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport)
        transport.closed = True
        with self.assertRaisesRegex(OpenXROverlayError, 'renderer exited'):
            presenter.dashboard_visible()
        presenter.close()
        self.assertFalse(presenter.initialized)

    def test_new_cleanup_failure_is_not_hidden_by_subsequent_process_reaping(self):
        class Process:
            code = None
            def poll(self):return self.code
        class OwnedTransport(Transport):
            def __init__(self):
                super().__init__()
                self.process = Process()
                self.fail_close = False
            def close(self):
                super().close()
                self.process.code = 0
                if self.fail_close:
                    raise OpenXROverlayError('new Close failure')
        for stage in ('destroy', 'close', 'ipd-fallback-then-destroy'):
            with self.subTest(stage=stage):
                transport = OwnedTransport()
                presenter = OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport)
                if stage == 'ipd-fallback-then-destroy':
                    transport.ipd = OpenXROverlayError('views unavailable', status=2)
                    self.assertAlmostEqual(presenter.read_ipd().selected_meters(), .063)
                if stage == 'close':transport.fail_close = True
                else:transport.failure = 2
                with self.assertRaises(OpenXROverlayError):presenter.close()
                self.assertTrue(transport.closed)
                self.assertEqual(transport.process.poll(),0)
                self.assertFalse(presenter.initialized)

    def test_handled_renderer_failure_keeps_its_result_when_cleanup_finds_eof(self):
        transport = Transport()
        presenter = OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport)
        transport.failure = 5
        with self.assertRaisesRegex(OpenXROverlayError,'simulated operation failure'):
            presenter.present((0,0,1),0,5)
        transport.closed = True
        presenter.close()
        self.assertFalse(presenter.initialized)

    def test_constructor_preserves_initial_failure_if_destroy_also_fails(self):
        class BrokenTransport(Transport):
            def request(self, opcode, handle=0, payload=b''):
                if opcode == 7:raise OpenXROverlayError('original upload failure')
                if opcode == 2:raise OpenXROverlayError('secondary Destroy failure')
                return super().request(opcode,handle,payload)
        transport = BrokenTransport()
        with self.assertRaisesRegex(OpenXROverlayError,'original upload failure'):
            OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport)
        self.assertTrue(transport.closed)

    def test_cleanup_failure_preserves_original_operation_error(self):
        transport = Transport()
        with self.assertRaisesRegex(RuntimeError,'original operation'):
            with OpenXRCalibrationPresenter(coordinate_map=self.mapping, transport=transport):
                transport.failure = 2
                raise RuntimeError('original operation')
        self.assertTrue(transport.closed)

    def test_sdk_backend_selection_reuses_calibration_workflow_and_never_initializes_openvr(self):
        from sranipal_linux import calibration_vr_client as vr
        with patch.dict(os.environ, {'SRANIPAL_LINUX_CALIBRATION_BACKEND':'openxr'}), patch.dict(
                os.environ, {k:v for k,v in os.environ.items() if k != 'SRANIPAL_LINUX_CALIBRATION_ARGS'}, clear=True), patch(
                'sranipal_linux.openxr_calibration_presenter.OpenXRCalibrationPresenter') as factory, patch.object(
                vr, 'OpenVRCalibrationPresenter') as openvr, patch.object(vr,'CalibrationClient') as client, patch.object(
                vr,'run') as run, patch.object(vr,'guide_fit'), patch.object(vr,'_finish_calibration'), redirect_stdout(StringIO()):
            display = factory.return_value.__enter__.return_value
            display.target_position.side_effect = tuple
            display.read_ipd.return_value = type('Reading', (), {
                'selected_meters': lambda self:.064, 'system_available':True,
                'property_error':0, 'source':'OpenXR stereo views'})()
            client.return_value.initial.return_value = 42
            self.assertEqual(vr.main(['--from-sdk']), 0)
            factory.assert_called_once()
            openvr.assert_not_called()
            self.assertTrue(run.call_args.kwargs['automatic'])
            self.assertTrue(run.call_args.kwargs['clear_before_collect'])
            self.assertAlmostEqual(run.call_args.kwargs['ipd_meters'], .064)
            client.return_value.release.assert_called_once_with(42)

    def test_openxr_setup_failure_happens_before_calibration_handle_allocation(self):
        from sranipal_linux import calibration_vr_client as vr
        with patch('sranipal_linux.openxr_calibration_presenter.OpenXRCalibrationPresenter',
                   side_effect=OpenXROverlayError('overlay extension unavailable')), patch.object(
                vr,'CalibrationClient') as client, redirect_stderr(StringIO()):
            self.assertEqual(vr.main(['--backend','openxr','--frame','headset',
                                      '--target-profile','windows-five','--new-handle']),1)
            client.return_value.initial.assert_not_called()

    def test_fixation_validation_can_use_openxr_without_calibration_commands(self):
        from sranipal_linux import gaze_validation as validation
        from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
        with patch('sranipal_linux.openxr_calibration_presenter.OpenXRCalibrationPresenter') as factory, patch.object(
                validation, 'OpenVRCalibrationPresenter') as openvr, patch.object(
                validation, 'measure', return_value={'binocular_samples': 1}) as measure, patch(
                'sranipal_linux.calibration_client.CalibrationClient') as control, redirect_stderr(StringIO()), redirect_stdout(StringIO()) as output:
            self.assertEqual(validation.main(['--backend','openxr','--seconds','2','--settle-seconds','2']),0)
            factory.assert_called_once()
            openvr.assert_not_called()
            control.assert_not_called()
            self.assertEqual(measure.call_count, len(WINDOWS_FIVE_TARGETS))
            self.assertIn('"presentation_backend": "openxr"',output.getvalue())
