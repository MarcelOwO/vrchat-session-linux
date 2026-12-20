"""Prediction diagnosis must preserve live output and retain private traces."""
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import numpy as np

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_postprocess import EyePostprocessor
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.frames import Verbose
from test_eye_runtime import Session, packet, pair


def pipeline():
    tracker = EyeTracker.__new__(EyeTracker)
    tracker.postprocessor = EyePostprocessor()
    tracker.infer = lambda image:np.array([.9,.5,.5,.1,.1],dtype=np.float32)
    return EyePipeline(tracker=tracker)


class PredictionTraceTests(unittest.TestCase):
    def test_trace_preserves_sdk_history_and_records_both_image_sources(self):
        for with_images in (False, True):
            with self.subTest(with_images=with_images):
                outputs = [[], []]
                runtimes = [EyeRuntime(Session(), pipeline=pipeline(), publish_eye_image=with_images,
                                       publisher=lambda frame, _index=i, **extra:
                                           outputs[_index].append((bytes(frame), extra)))
                            for i in range(2)]
                stream = io.StringIO()
                runtimes[0].enable_prediction_diagnostics(stream=stream)
                try:
                    verbose = Verbose()
                    for eye in (verbose.left, verbose.right):
                        eye.validity = 9
                        eye.openness = 1.
                    for i in range(24):
                        verbose.right.validity = 8 if i%2 else 9
                        for runtime in runtimes:
                            runtime.consume(packet(0x50b,pair(i//2)))
                            runtime.consume(packet(0x505,HtcCallbackSample(i,i*8,bytes(verbose))))
                    self.assertEqual(outputs[0],outputs[1])
                    self.assertEqual(runtimes[0].pipeline.tracker.postprocessor.memory,
                                     runtimes[1].pipeline.tracker.postprocessor.memory)
                    rows = [json.loads(line) for line in stream.getvalue().splitlines()]
                    self.assertEqual(len(rows),24)
                    self.assertEqual([x['source_frame'] for x in rows[-1]['image_sources']],[11,11])
                    self.assertEqual(runtimes[0].prediction_diagnostics.report()['frames'],24)
                    self.assertIsNone(runtimes[1].prediction_diagnostics)
                finally:
                    for runtime in runtimes:runtime.close()

    def test_cli_trace_is_private_closed_and_existing_path_prevents_device_access(self):
        from sranipal_linux.eye_service_cli import parser, run
        from test_eye_service_cli import Transport, Link, Session as CliSession, Service
        class TraceService(Service):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.runtime = SimpleNamespace(enable_prediction_diagnostics=self.configure)
            def configure(self, *, stream):
                self.stream = stream
                stream.write('{"test":true}\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'predictions.jsonl'
            args = parser().parse_args(['--device','unused','--channel','0','--info-method','read',
                '--response-profile','platform-service','--clock-method','ctrl1','--sync-interval','2',
                '--duration','.2','--record-eye-predictions',str(path)])
            ticks = iter(i*.05 for i in range(100))
            options = dict(transport_factory=Transport,link_factory=Link,session_factory=CliSession,
                           service_factory=TraceService,pipeline_factory=object,clock=lambda:next(ticks))
            self.assertEqual(run(args,**options),0)
            self.assertTrue(Service.instance.stream.closed)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.assertEqual(json.loads(path.read_text()),{'test':True})
            options['transport_factory'] = lambda node:self.fail('device opened before trace validation')
            with self.assertRaises(FileExistsError):run(args,**options)
            self.assertEqual(json.loads(path.read_text()),{'test':True})
            args.association = 'wearable-only'
            with self.assertRaisesRegex(ValueError,'requires an image association'):run(args,**options)
