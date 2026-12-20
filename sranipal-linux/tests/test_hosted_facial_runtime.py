"""One facial inference feeds independent consumers without owning their lifetime."""
from dataclasses import replace
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from sranipal_linux.lip_capture import FacialCaptureError, FacialFrame, FacialFrameWaitTimeout
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
from sranipal_linux.lip_runtime import FacialRuntime, FacialRuntimeState
from sranipal_linux.lip_service_cli import parser, run
from sranipal_linux.lip_tracker import LipTracker, LipTrackerV1, LipTrackerDual


class Capture:
    def __init__(self, *frames):
        self.frames = iter(frames)
        self.closed = False

    def read(self):
        result = next(self.frames)
        if isinstance(result, BaseException):
            raise result
        return result

    def close(self):
        self.closed = True


class Model:
    def __init__(self):
        self.calls = 0
        self.raw = np.full((1, 30), .2, dtype=np.float32)
        self.raw[0, 0] = .9

    def run(self, image):
        self.calls += 1
        return [self.raw]


def tracker(kind=LipTrackerDual):
    result = kind.__new__(kind)
    result.model = Model()
    result.postprocessor = LipPostprocessorV1() if kind is LipTrackerV1 else LipPostprocessor()
    if kind is LipTrackerDual:
        result.legacy_postprocessor = LipPostprocessorV1()
    return result


def sample(sequence=938, timestamp=18_000_000):
    return FacialFrame(sequence, timestamp, bytes(range(256))*1250,
                       device_sequence=101, device_monotonic_ns=27_000_000)


class HostedFacialRuntimeTests(unittest.TestCase):
    def runtime(self, *frames, **options):
        options.setdefault('tracker', tracker())
        options.setdefault('publisher', lambda *args, **kwargs: None)
        options.setdefault('swap_halves', True)
        runtime = FacialRuntime(Capture(*frames), **options)
        self.addCleanup(runtime.close)
        return runtime

    def step(self, runtime, **kwargs):
        with patch('sranipal_linux.lip_tracker.preprocess_image', return_value=None):
            return runtime.step(**kwargs)

    def test_attachment_validates_without_io_and_detaches_without_closing_owners(self):
        runtime = self.runtime(sample())
        engine, sink = SimpleNamespace(feed=Mock(), close=Mock()), Mock()
        runtime.attach_hosted_facial(engine)
        runtime.attach_input_publisher(sink)
        self.assertEqual(runtime.tracker.model.calls, 0)
        self.assertFalse(runtime.capture.closed)
        with self.assertRaises(TypeError):
            runtime.attach_hosted_facial(object())
        with self.assertRaises(TypeError):
            runtime.attach_input_publisher(object())
        self.assertIs(runtime.hosted_facial, engine)
        self.assertIs(runtime.input_publisher, sink)
        runtime.close()
        self.assertIsNone(runtime.hosted_facial)
        self.assertIsNone(runtime.input_publisher)
        engine.close.assert_not_called()
        sink.close.assert_not_called()
        with self.assertRaises(RuntimeError):
            runtime.attach_hosted_facial(engine)
        with self.assertRaises(RuntimeError):
            runtime.attach_input_publisher(sink)

    def test_one_packing_and_inference_share_immutable_inputs_after_both_publications(self):
        events, outputs, feeds = [], [], []
        def publish(frame, **metadata):
            events.append('continuous')
            outputs.append((frame, metadata))
        def feed(image, raw, **metadata):
            events.append('hosted')
            feeds.append((image, raw, metadata))
        sink = Mock(side_effect=lambda *args, **kwargs: events.append('input'))
        frame = sample()
        runtime = self.runtime(frame, publisher=publish, publish_preview=True)
        runtime.attach_hosted_facial(SimpleNamespace(feed=feed))
        runtime.attach_input_publisher(sink)
        with patch.object(FacialFrame, 'packed_pixels', autospec=True,
                          side_effect=FacialFrame.packed_pixels) as packing:
            self.step(runtime, timestamp_ms=-3)
        self.assertEqual(packing.call_count, 1)
        self.assertEqual(runtime.tracker.model.calls, 1)
        self.assertEqual(events, ['continuous', 'continuous', 'hosted', 'input'])
        image, raw, metadata = feeds[0]
        self.assertIsInstance(image, bytes)
        self.assertIsInstance(raw, tuple)
        self.assertEqual(len(raw), 30)
        self.assertEqual(image, frame.packed_pixels(swap_halves=True))
        self.assertIs(outputs[0][1]['preview'], image)
        self.assertIs(outputs[1][1]['preview'], image)
        self.assertEqual([output.frame for output, _ in outputs], [1, 1])
        self.assertEqual(metadata, {'timestamp_ms': -3,
                                   'published_ns': runtime.last_frame_monotonic_ns})
        self.assertEqual(sink.call_args.args, (image, raw))
        self.assertEqual(sink.call_args.kwargs, metadata)
        runtime.tracker.model.raw[:] = 0
        self.assertGreater(raw[0], .8)

    def test_hooks_preserve_continuous_outputs_and_histories_for_all_sdk_versions(self):
        for kind in (LipTrackerV1, LipTracker, LipTrackerDual):
            with self.subTest(kind=kind.__name__):
                frames = [sample(index) for index in range(4)]
                outputs = [[], []]
                standalone = self.runtime(*frames, tracker=tracker(kind),
                    publisher=lambda frame: outputs[0].append(bytes(frame)))
                hooked = self.runtime(*frames, tracker=tracker(kind),
                    publisher=lambda frame: outputs[1].append(bytes(frame)))
                hooked.attach_input_publisher(lambda *args, **kwargs: None)
                for index in range(4):
                    self.step(standalone, timestamp_ms=index*16)
                    self.step(hooked, timestamp_ms=index*16)
                self.assertEqual(outputs[0], outputs[1])
                self.assertEqual(bytes(standalone.tracker.postprocessor.memory),
                                 bytes(hooked.tracker.postprocessor.memory))
                if kind is LipTrackerDual:
                    self.assertEqual(bytes(standalone.tracker.legacy_postprocessor.memory),
                                     bytes(hooked.tracker.legacy_postprocessor.memory))
                self.assertEqual((standalone.tracker.model.calls, hooked.tracker.model.calls), (4, 4))

    def test_custom_tracker_keeps_process_capture_without_hooks(self):
        custom = SimpleNamespace(process_capture=Mock(return_value=object()))
        runtime = self.runtime(sample(), tracker=custom)
        with self.assertRaisesRegex(TypeError, 'predict_image and process_raw'):
            runtime.attach_input_publisher(lambda *args, **kwargs: None)
        runtime.attach_input_publisher(None)
        runtime.attach_hosted_facial(None)
        runtime.step(timestamp_ms=8)
        custom.process_capture.assert_called_once()
        self.assertEqual(custom.process_capture.call_args.kwargs,
                         {'swap_halves': True, 'frame_sequence': 1, 'timestamp_ms': 8})

    def test_consumers_fail_independently_without_repeating_or_stopping_capture(self):
        engine = SimpleNamespace(feed=Mock(side_effect=[ValueError('bad hosted input')]*2+[None]))
        sink = Mock(side_effect=[RuntimeError('closed sink'), None, None])
        published = []
        runtime = self.runtime(sample(), sample(), sample(), publisher=published.append)
        runtime.attach_hosted_facial(engine)
        runtime.attach_input_publisher(sink)
        with patch('sranipal_linux.lip_runtime.sys.stderr') as stderr:
            for index in range(3):
                self.step(runtime, timestamp_ms=index)
        self.assertEqual(runtime.tracker.model.calls, 3)
        self.assertEqual(len(published), 6)
        self.assertEqual(runtime.state, FacialRuntimeState.RUNNING)
        self.assertFalse(runtime.capture.closed)
        self.assertEqual(runtime.frames_published, 3)
        self.assertEqual((runtime.hosted_feed_errors, runtime.input_publication_errors), (2, 1))
        self.assertIsNone(runtime.last_hosted_feed_error)
        self.assertIsNone(runtime.last_input_publication_error)
        self.assertEqual(engine.feed.call_count, 3)
        self.assertEqual(sink.call_count, 3)
        self.assertEqual(stderr.flush.call_count, 2)

    def test_processing_failure_preserves_numerical_rollback_and_does_not_feed(self):
        runtime = self.runtime(sample())
        engine, sink = SimpleNamespace(feed=Mock()), Mock()
        runtime.attach_hosted_facial(engine)
        runtime.attach_input_publisher(sink)
        before = bytes(runtime.tracker.legacy_postprocessor.memory)
        with patch.object(runtime.tracker.postprocessor, 'step', side_effect=ValueError('invalid prediction')):
            with self.assertRaisesRegex(ValueError, 'invalid prediction'):
                self.step(runtime, timestamp_ms=1)
        self.assertEqual(bytes(runtime.tracker.legacy_postprocessor.memory), before)
        engine.feed.assert_not_called()
        sink.assert_not_called()
        self.assertEqual(runtime.state, FacialRuntimeState.FAILED)

    def test_publication_failure_does_not_feed_and_timeout_does_not_detach(self):
        runtime = self.runtime(FacialFrameWaitTimeout('wait'), sample(),
                               publisher=Mock(side_effect=OSError('publish failed')))
        engine, sink = SimpleNamespace(feed=Mock()), Mock()
        runtime.attach_hosted_facial(engine)
        runtime.attach_input_publisher(sink)
        with self.assertRaises(FacialFrameWaitTimeout):
            self.step(runtime, timestamp_ms=1)
        self.assertIs(runtime.hosted_facial, engine)
        self.assertIs(runtime.input_publisher, sink)
        self.assertEqual(runtime.tracker.model.calls, 0)
        with self.assertRaisesRegex(OSError, 'publish failed'):
            self.step(runtime, timestamp_ms=2)
        engine.feed.assert_not_called()
        sink.assert_not_called()
        self.assertEqual(runtime.last_failure_stage, 'publication')

    def test_capture_replacement_shares_tracker_but_uses_independent_camera_metadata(self):
        model = tracker()
        inputs = []
        first = self.runtime(sample(), tracker=model)
        first.attach_input_publisher(lambda *args, **kwargs: inputs.append(kwargs))
        with patch('sranipal_linux.lip_tracker.preprocess_image', return_value=None):
            first.step_device_monotonic()
        first.close()
        numerical = bytes(model.postprocessor.memory)
        second = self.runtime(sample(sequence=0, timestamp=4_000_000), tracker=model)
        second.attach_input_publisher(lambda *args, **kwargs: inputs.append(kwargs))
        self.assertEqual(bytes(second.tracker.postprocessor.memory), numerical)
        with patch('sranipal_linux.lip_tracker.preprocess_image', return_value=None):
            second.step_host_monotonic()
        self.assertEqual([row['timestamp_ms'] for row in inputs], [27, 4])
        self.assertEqual((first.source_frame_counter, second.source_frame_counter), (1, 1))
        self.assertEqual(model.model.calls, 2)

    def test_real_hosted_modules_start_with_independent_history_and_camera_sequence(self):
        from sranipal_linux.hosted_facial import HostedFacialModules
        from sranipal_linux.runtime_protocol import ModuleCommand
        runtime = self.runtime(sample(), sample(), sample())
        self.step(runtime, timestamp_ms=16)
        self.step(runtime, timestamp_ms=32)
        engine = HostedFacialModules()
        for kind in (9, 10, 15):
            engine.create(kind, kind)
            engine.command(ModuleCommand.INITIALIZE, kind, kind, 0, 1)
            engine.command(ModuleCommand.START, kind, kind, 1, 2)
        engine.link(9, 10, True)
        engine.link(9, 15, True)
        runtime.attach_hosted_facial(engine)
        continuous = self.step(runtime, timestamp_ms=48)
        fresh = tracker()
        expected = fresh.process_raw(runtime.tracker.model.raw[0], frame_sequence=1, timestamp_ms=48)
        self.assertEqual(runtime.tracker.model.calls, 3)
        self.assertEqual([frame.frame for frame in continuous], [3, 3])
        camera = engine.read(9)
        self.assertEqual(camera.fields[1:], (struct.pack('<i', 1), struct.pack('<i', 48)))
        for kind, frame in zip((10, 15), expected):
            snapshot = engine.read(kind)
            self.assertEqual(snapshot.fields[0], np.asarray(frame.weights, dtype='<f4').tobytes())
            self.assertEqual(snapshot.fields[1:], camera.fields)
            self.assertEqual(snapshot.published_monotonic_ns, runtime.last_frame_monotonic_ns)
        self.assertEqual(fresh.model.calls, 0)


class HostedFacialCliTests(unittest.TestCase):
    def args(self, *extra):
        return parser().parse_args(['--node', '/dev/video4', '--packing', 'native', '--version', 'both',
                                   '--timestamp', 'host-monotonic', '--duration', '3', '--hosted-input', *extra])

    def candidate(self):
        return FacialCameraCandidate('/dev/video4', '0bb4:0321', 'HTC Multimedia Camera',
                                     0, '/sys/fake/same-usb-interface', 0, b'serial')

    def server_module(self, servers, *, fail_start=False):
        class Server:
            def __init__(self, source_id):
                self.source_id = source_id
                self.started = self.closed = False
                self.generation = 0
                self.retired = []
                self.rows = []
                servers.append(self)
            def start(self):
                if fail_start:
                    raise PermissionError('input socket permission')
                self.started = True
                return self
            def next_generation(self):
                self.generation += 1
                return self.generation
            def retire_generation(self):
                self.retired.append(self.generation)
            def publish(self, image, raw, **metadata):
                self.rows.append(metadata)
            def snapshot(self):
                return {'generation':self.generation, 'published':len(self.rows)}
            def close(self):
                self.closed = True
        return SimpleNamespace(FacialInputServer=Server)

    def test_same_camera_recovery_keeps_server_identity_tracker_and_new_generation(self):
        original = self.candidate()
        moved = replace(original, node='/dev/video19')
        discoveries = iter(((original,), (moved,)))
        servers, opened, captures = [], [], []
        now = [0.]
        def factory(candidate, **options):
            retained = options.pop('tracker', None)
            capture = Capture(sample(), FacialCaptureError('camera disappeared')) if not opened else Capture(sample(0))
            captures.append(capture)
            runtime = FacialRuntime(capture, retained or tracker(), swap_halves=options['swap_halves'],
                publisher=lambda *args, **kwargs: now.__setitem__(0, .5 if len(opened)==1 else 3.))
            opened.append((candidate, runtime, retained))
            return runtime
        def wait_for_camera(seconds):
            self.assertEqual(servers[0].retired, [1])
            now[0] += seconds
        with patch.dict('sys.modules', {'sranipal_linux.facial_input': self.server_module(servers)}), \
             patch('sranipal_linux.lip_tracker.preprocess_image', return_value=None):
            result = run(self.args('--reconnect'), discover=discoveries.__next__, runtime_factory=factory,
                         clock=lambda: now[0], sleep=wait_for_camera)
        self.assertEqual(result, 0)
        self.assertEqual(len(servers), 1)
        server = servers[0]
        self.assertEqual(server.source_id, original.camera_id)
        self.assertEqual([item[0].node for item in opened], ['/dev/video4', '/dev/video19'])
        self.assertIs(opened[1][2], opened[0][1].tracker)
        self.assertEqual([row['generation'] for row in server.rows], [1, 2])
        self.assertEqual(opened[1][1].tracker.model.calls, 2)
        self.assertTrue(server.closed and all(capture.closed for capture in captures))

    def test_other_camera_is_not_accepted_during_recovery(self):
        original = self.candidate()
        other = replace(original, sysfs_device='/sys/other/interface', usb_serial=b'other')
        discoveries = iter(((original,), (other,)))
        servers, opened = [], []
        runtime = FacialRuntime(Capture(FacialCaptureError('disconnected')), tracker(),
                                swap_halves=False, publisher=lambda frame: None)
        def factory(*args, **kwargs):
            opened.append(args[0])
            return runtime
        with patch.dict('sys.modules', {'sranipal_linux.facial_input': self.server_module(servers)}):
            with self.assertRaisesRegex(FacialCaptureError, 'disconnected'):
                run(self.args('--reconnect', '--reconnect-attempts', '1'), discover=discoveries.__next__,
                    runtime_factory=factory, clock=lambda: 0., sleep=lambda seconds: None)
        self.assertEqual(opened, [original])
        self.assertEqual(servers[0].generation, 1)
        self.assertTrue(servers[0].closed)

    def test_input_server_start_failure_is_explicit_and_cleans_up_before_capture(self):
        servers, factory = [], Mock()
        with patch.dict('sys.modules', {'sranipal_linux.facial_input': self.server_module(servers, fail_start=True)}):
            with self.assertRaisesRegex(PermissionError, 'input socket permission'):
                run(self.args(), discover=lambda: (self.candidate(),), runtime_factory=factory)
        factory.assert_not_called()
        self.assertTrue(servers[0].closed)

    def test_opt_in_requires_declared_runtime_capability_and_closes_both_owners(self):
        servers = []
        custom = SimpleNamespace(close=Mock())
        with patch.dict('sys.modules', {'sranipal_linux.facial_input': self.server_module(servers)}):
            with self.assertRaisesRegex(TypeError, 'attach_input_publisher'):
                run(self.args(), discover=lambda: (self.candidate(),), runtime_factory=lambda *args, **kwargs: custom)
        custom.close.assert_called_once()
        self.assertTrue(servers[0].closed)


if __name__ == '__main__':
    unittest.main()
