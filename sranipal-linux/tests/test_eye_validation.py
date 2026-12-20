from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch

import numpy as np

from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.eye_validation import capture, compare, main
from sranipal_linux.frames import EyeDataV2, Verbose, publish


class EyeValidationTests(unittest.TestCase):
    def test_replay_from_native_sdk_with_known_slot_difference(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        tracker = EyeTracker()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=tmp):
            archive = Path(tmp)/'eye.bin'
            image = np.arange(20000,dtype=np.uint8).reshape(100,200)
            result = tracker.process_image(image, frame_sequence=-1, timestamp_ms=42,
                                           left_origin_valid=True, right_origin_valid=False)
            weights = list(result.processed[:6])
            weights[4] += .125
            camera = Verbose()
            camera.left.validity = 1
            frame = EyeDataV2()
            frame.frame_sequence, frame.timestamp = -1, 42
            publish(frame, eye_aux=bytes(camera)+struct.pack('<6f',*weights)+image.tobytes())
            with redirect_stdout(io.StringIO()) as live:
                self.assertEqual(main(['--sdk-library',library,'--frames','1','--save-capture',str(archive)]),0)
            with patch('sranipal_linux.eye_validation.capture',side_effect=AssertionError), redirect_stdout(io.StringIO()) as replay:
                self.assertEqual(main(['--replay',str(archive)]),0)
            self.assertEqual(replay.getvalue(),live.getvalue())
            report = json.loads(replay.getvalue())
            self.assertEqual(report['sdk_library_sha256'],hashlib.sha256(Path(library).read_bytes()).hexdigest())
            self.assertEqual(report['max_absolute_error'],[0,0,0,0,.125,0])
            self.assertEqual(report['reference_span'],[0]*6)

    def test_partial_and_corrupt_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp)/'source.dll'
            library.write_bytes(b'fixture')
            archive = Path(tmp)/'eye.bin'
            with patch('sranipal_linux.eye_validation.capture',return_value=[]), redirect_stdout(io.StringIO()):
                self.assertEqual(main(['--sdk-library',str(library),'--save-capture',str(archive)]),2)
            library.unlink()
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(['--replay',str(archive)]),2)
            self.assertEqual(json.loads(output.getvalue())['frames_compared'],0)
            archive.write_bytes(archive.read_bytes()[:-1])
            self.assertEqual(main(['--replay',str(archive)]),1)

    def test_getter_deduplicates_polls_but_keeps_changed_images_and_sequence_wrap(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=tmp):
            frame = EyeDataV2()
            frame.frame_sequence = 2147483647
            def emit(value):
                publish(frame, eye_aux=bytes(224)+bytes([value])*20000)
            emit(0)
            steps = iter([(2147483647,0),(-2147483648,1),(-2147483648,2)])
            def advance(_):
                frame.frame_sequence, value = next(steps)
                emit(value)
            samples = capture(Path(library),3,1.,clock=lambda:0,sleep=advance)
            report = compare(samples)
            self.assertEqual((report['frames_compared'], report['sequence_discontinuities'], report['preview_changes']),
                             (3,1,2))
