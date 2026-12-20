"""Compare camera sensitivity changes in a running native eye stream."""
import ctypes as C
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.frames import EyeData, EyeDataV2
from test_rust_eye_replay import reference
from test_rust_eye_stream import EXE, exchange, gaze, payload, python_session, wire
from test_rust_eye_stream_lifecycle import running


@unittest.skipUnless(EXE.is_file(), 'Build the Rust eye stream executable')
class StreamGazeTests(unittest.TestCase):
    @enrolled_eye_sdk
    def test_dynamic_sensitivity_matches_reference_and_both_sdk_views(self):
        # Include repeated camera millisecond ticks, alternating gaze and a
        # repeated write of the same factor which resets the original filters.
        settings = {2: .007, 6: .007, 10: 1., 14: 0.}
        records = [gaze(n, 200, x_fixed=(-1 if n % 2 else 1) * 40000) for n in range(20)]
        unfiltered = reference(records, 'wearable-only')
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        sdk = C.CDLL(library) if library else None
        registered = []
        with tempfile.TemporaryDirectory() as temp:
            reference_dir, native = Path(temp)/'python', Path(temp)/'rust'
            with (
                python_session(reference_dir, 'wearable-only', gaze_parameters=True) as (service, usb),
                running(native) as child,
                patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(native), SRANIPAL_LINUX_HID_NODE='frame'),
            ):
                start = time.monotonic_ns() // 1000 - 40_000
                try:
                    for n, (message, _) in enumerate(records):
                        usb.now = start + n*777
                        usb.sample = [start, start-200, start] if n == 0 else None
                        usb.data = wire(message)
                        row = {'now_us': usb.now, 'sample': usb.sample, 'usb_hex': usb.data.hex()}
                        if n in settings:
                            row['gaze_sensitivity'] = settings[n]
                            service.runtime.set_gaze_sensitivity(settings[n])
                        self.assertEqual(len(service.step(usb.seconds() + .02)), 1)
                        self.assertEqual(exchange(child, row)['sequences'], [n])
                        actual = payload(native)[0]
                        self.assertEqual(actual, payload(reference_dir)[0])
                        measured = EyeDataV2.from_buffer_copy(unfiltered[n][0]).verbose
                        filtered = EyeDataV2.from_buffer_copy(actual)
                        if n in (3, 7, 9, 15, 19):
                            self.assertNotEqual(filtered.verbose.left.direction.x, measured.left.direction.x)
                        elif n in (0, 1, 2, 6, 10, 11, 13, 14):
                            self.assertEqual(bytes(filtered.verbose), bytes(measured))
                        if sdk is not None:
                            if not registered:
                                for kind in (0, 2):
                                    self.assertEqual(sdk.Initial(kind, None), 0)
                                    registered.append(kind)
                            v1, v2 = EyeData(), EyeDataV2()
                            self.assertEqual(sdk.GetEyeData(C.byref(v1)), 0)
                            self.assertEqual(sdk.GetEyeData_v2(C.byref(v2)), 0)
                            self.assertEqual(bytes(v1.verbose), bytes(filtered.verbose))
                            self.assertEqual(bytes(v2), bytes(filtered))
                    self.assertTrue(exchange(child, {'disconnect': True})['disconnected'])
                    self.assertEqual(child.wait(timeout=3), 0, child.stderr.read())
                finally:
                    for kind in registered:
                        self.assertEqual(sdk.Release(kind), 0)
