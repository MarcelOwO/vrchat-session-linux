"""Exercise ownership, bypass and diagnostics at the native predictor service boundary."""
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from sranipal_linux import eye_service_cli as cli
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.rust_eye_predictor import RustEyePredictor
from sranipal_linux.rust_library import default_library
from sranipal_linux.usb_transport import EyeUsbDisconnected
from test_hosted_eye_runtime import Hosted, Session, image_pair, measurement, packet


class NativePredictorSelectionTests(unittest.TestCase):
    def test_one_owner_across_verified_generations_then_closed(self):
        args = cli.parser().parse_args(['--device', 'auto', '--channel', 'auto',
            '--info-method', 'query', '--response-profile', 'platform-service', '--clock-method', 'auto',
            '--association', 'htc-buffer', '--sync-interval', '2', '--rust-eye-prediction',
            '--reconnect-after-streaming'])
        predictor = MagicMock()
        predictor.__enter__.return_value = predictor
        seen = []

        def attempt(current, **options):
            seen.append(options['pipeline_factory']())
            if len(seen) == 1:
                options['on_first_stream'](SimpleNamespace(sysfs_name='2-3.4'), 'unit', None, None)
                raise EyeUsbDisconnected('simulated removal')
            self.assertEqual((current.device_sysfs, current.unit_serial), ('2-3.4', 'unit'))
            return 0

        with patch('sranipal_linux.rust_eye_predictor.RustEyePredictor', return_value=predictor) as make:
            with patch.object(cli, '_run_once', side_effect=attempt):
                self.assertEqual(cli.run(args, sleep=lambda _: None), 0)
        self.assertEqual(seen, [predictor, predictor])
        make.assert_called_once_with()
        predictor.__exit__.assert_called_once()

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust predictor library')
    def test_bypassed_diagnostics_and_hosted_share_only_requested_raw(self):
        with RustEyePredictor() as predictor:
            runtime = EyeRuntime(Session(), pipeline=predictor, publish_eye_image=True,
                                 publisher=lambda *args, **kwargs: None)
            self.assertEqual((runtime.prediction_backend, runtime.hosted_eye_numeric_backend), ('rust', 'rust'))
            runtime.enable_prediction_diagnostics()
            runtime.set_prediction_bypass(12, True)
            runtime.set_prediction_bypass(14, True)
            hosted = Hosted(needs_raw=False)
            runtime.attach_hosted_eye(hosted)
            runtime.consume(packet(0x50b, image_pair()))
            runtime.consume(packet(0x505, measurement(1)))
            self.assertIsNone(hosted.feeds[-1][2])
            self.assertEqual(predictor.inference_cache_info['actual_model_runs'], 0)
            # A client can Start after continuous computation but before the
            # host receives this packet. The newly linked branch needs it now.
            runtime.publisher = lambda *args, **kwargs: setattr(hosted, 'require_raw', True)
            runtime.consume(packet(0x505, measurement(2)))
            self.assertEqual(len(hosted.feeds[-1][2]), 5)
            stats = runtime.prediction_diagnostics.report()
            self.assertEqual((stats['frames'], stats['raw_frames'], stats['last_frame']['stage']), (2, 0, 'bypass'))
            runtime.set_prediction_bypass(14, False)
            runtime.consume(packet(0x505, measurement(3)))
            self.assertEqual(runtime.prediction_diagnostics.report()['raw_frames'], 1)
            self.assertEqual(predictor.inference_cache_info, {'actual_model_runs': 1, 'cache_hits': 1})
            runtime.close()

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust predictor library')
    def test_wearable_fallback_retires_image_outputs_but_remembers_hosted_backend(self):
        with RustEyePredictor() as predictor:
            runtime = EyeRuntime(Session(), pipeline=predictor, publisher=lambda _: None)
            runtime.use_wearable_measurements()
            self.assertIsNone(runtime.prediction_backend)
            self.assertEqual(runtime.hosted_eye_numeric_backend, 'rust')
            runtime.consume(packet(0x505, measurement(7)))
            self.assertEqual(predictor.inference_cache_info['actual_model_runs'], 0)
            runtime.close()


if __name__ == '__main__':
    unittest.main()
