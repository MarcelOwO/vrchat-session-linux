from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from sranipal_linux.frames import LipWire, publish
from sranipal_linux.lip_tracker import LipTracker
from sranipal_linux.lip_validation import capture, compare


class LipValidationTests(unittest.TestCase):
    def test_native_stalls_preserve_only_completed_getters_on_disk(self):
        from contextlib import redirect_stderr, redirect_stdout
        from functools import partial
        import io
        import json
        import subprocess
        from sranipal_linux import lip_validation as recorder

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root/'mock.so'
            source = Path(__file__).parent/'native/lip_reference_stall.c'
            subprocess.run(['cc', '-shared', '-fPIC', '-o', sdk, source], check=True)
            bounded = partial(recorder.capture_bounded, startup_teardown_seconds=1.5)
            for version, point, requested in [(1, 'initial', 2), (1, 'getter', 2), (2, 'release', 1)]:
                with self.subTest(version=version, point=point):
                    archive = root/f'{point}.bin'
                    output, stderr = io.StringIO(), io.StringIO()
                    with patch.dict(os.environ, LIP_TEST_STALL=point), patch.object(recorder, 'capture_bounded', bounded), \
                            redirect_stdout(output), redirect_stderr(stderr):
                        status = recorder.main(['--sdk-library', str(sdk), '--frames', str(requested),
                                                '--seconds', '.2', '--version', str(version), '--record-only', str(archive)])
                    self.assertEqual(status, 1)
                    self.assertIn('exceeded', stderr.getvalue())
                    if point == 'initial':
                        self.assertFalse(archive.exists())
                        continue
                    report = json.loads(output.getvalue())
                    self.assertEqual(report['frames_recorded'], 1)
                    self.assertIn('exceeded', report['capture_error'])
                    samples, saved_version, target, _ = recorder.load_capture(archive)
                    self.assertEqual((saved_version, target), (version, requested))
                    self.assertEqual([s[:2] for s in samples], [(1, 17)])
                    self.assertEqual(samples[0][2], bytes([1])*320000)
                    self.assertEqual(samples[0][3], tuple(i / 128 for i in range(27 if version == 1 else 60)))
            sdk.unlink()
            for name, expected_exit in [('getter', 2), ('release', 0)]:
                with redirect_stdout(io.StringIO()) as replay:
                    self.assertEqual(recorder.main(['--replay', str(root/f'{name}.bin')]), expected_exit)
                self.assertEqual(json.loads(replay.getvalue())['frames_compared'], 1)

    def test_same_preview_replay_through_public_getter(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        model = LipTracker()
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            def emit(seq):
                image = np.random.default_rng(seq).integers(0, 256, (400,800), dtype=np.uint8)
                frame = model.process_image(image, frame_sequence=seq, timestamp_ms=10*seq)
                if seq == 3:
                    frame.weights[3] += .25
                publish(frame, preview=image.tobytes())
            emit(1)
            ticks = iter((0, 0, 0, 0, 20))
            steps = iter((None, 3, None))
            def advance(_):
                seq = next(steps)
                if seq is not None:
                    emit(seq)
            samples = capture(Path(library), 3, 10., clock=ticks.__next__, sleep=advance)
            from sranipal_linux.lip_validation import load_capture, save_capture
            import hashlib
            archive = Path(directory)/'face.bin'
            save_capture(archive,samples,2,3,hashlib.sha256(Path(library).read_bytes()).hexdigest())
            recovered, version, requested, _ = load_capture(archive)
            self.assertEqual((version,requested), (2,3))
            self.assertEqual(recovered,samples)
            report = compare(recovered)
            self.assertEqual(report['frames_compared'], 2)
            self.assertEqual(report['sequence_discontinuities'], 1)
            self.assertEqual(report['preview_changes'], 1)
            self.assertEqual(len(report['weights']), 60)
            jaw = report['weights'][3]
            self.assertEqual(jaw['name'], 'JawOpen')
            self.assertAlmostEqual(jaw['mean_absolute_error'], .125, places=6)
            self.assertAlmostEqual(jaw['max_absolute_error'], .25, places=6)
            self.assertEqual(report['weights'][0]['max_absolute_error'], 0)
            self.assertAlmostEqual(jaw['reference_span'], .25, places=6)
            self.assertEqual(jaw['replay_span'], 0)

    def test_archived_sdk_capture_replays_without_library_and_preserves_rollover(self):
        import io
        import json
        from contextlib import redirect_stdout
        from sranipal_linux.lip_validation import main, load_capture, save_capture
        for version, width in ((1,27),(2,60)):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                dll = Path(directory)/'reference.dll'
                dll.write_bytes(b'library identity fixture')
                path = Path(directory)/'reference.bin'
                samples = [(n,t,bytes([i])*320000,(i/4.,)*width) for i,(n,t) in enumerate(
                    ((2147483647,2147483646),(-2147483648,-2147483647),(-2147483645,-2147483645),(-2147483646,-2147483646),(-2147483646,-2147483645)))]
                with patch('sranipal_linux.lip_validation.capture_bounded',return_value=(samples,None)), redirect_stdout(io.StringIO()) as live:
                    self.assertEqual(main(['--sdk-library',str(dll),'--frames','6','--version',str(version),
                                           '--save-capture',str(path)]),2)
                dll.unlink()
                with patch('sranipal_linux.lip_validation.capture_bounded',side_effect=AssertionError), redirect_stdout(io.StringIO()) as replay:
                    self.assertEqual(main(['--replay',str(path)]),2)
                report = json.loads(replay.getvalue())
                self.assertEqual(report,json.loads(live.getvalue()))
                self.assertEqual(report['skipped_sequence_numbers'],2)
                self.assertEqual(report['backwards_or_reset_sequences'],1)
                self.assertEqual(report['repeated_sequences'],1)
                self.assertEqual(report['backwards_or_reset_timestamps'],1)
                self.assertEqual(report['max_forward_sdk_timestamp_step'],3)
                self.assertEqual(load_capture(path)[0],samples)
                with self.assertRaises(FileExistsError):
                    save_capture(path,samples,version,6,report['sdk_library_sha256'])
                packet = path.read_bytes()
                for broken in (packet[:-1],packet+b'x',packet[:60]+bytes([packet[60]^1])+packet[61:]):
                    path.write_bytes(broken)
                    with self.assertRaises(ValueError):
                        load_capture(path)

    def test_capture_retains_changed_preview_with_reused_sdk_metadata(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            frame = LipWire()
            publish(frame, preview=bytes(320000))
            previews = iter((0,1))
            def update(_):
                publish(frame, preview=bytes([next(previews)])*320000)
            samples = capture(Path(library),2,1.,clock=lambda:0,sleep=update)
            self.assertEqual([sample[2][0] for sample in samples],[0,1])
            self.assertEqual(compare(samples)['repeated_sequences'],1)

    def test_weights_only_getter_cannot_supply_replay_input(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            publish(LipWire())
            with self.assertRaisesRegex(RuntimeError, 'preview'):
                capture(Path(library), 1, 1.)

    def test_legacy_command_compares_27_slots_through_v1_getter(self):
        import io
        import json
        from contextlib import redirect_stdout
        from sranipal_linux.lip_tracker import LipTrackerV1
        from sranipal_linux.lip_validation import main

        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        pixels = np.random.default_rng(14).integers(0, 256, (400,800), dtype=np.uint8)
        frame = LipTrackerV1().process_image(pixels, frame_sequence=1, timestamp_ms=70)
        frame.weights[26] += .25
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, SRANIPAL_LINUX_FRAME_DIR=directory), redirect_stdout(io.StringIO()) as out:
            publish(frame, preview=pixels.tobytes())
            self.assertEqual(main(['--sdk-library', library, '--version', '1', '--frames', '1']), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report['lip_version'], 1)
        weights = report['weights']
        self.assertEqual(len(weights), 27)
        self.assertTrue(all(row['max_absolute_error'] == 0 for row in weights[:26]))
        self.assertAlmostEqual(weights[26]['max_absolute_error'], .25, places=6)
        self.assertTrue(all(row['name'] is None for row in weights))
