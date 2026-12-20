"""Time image-enabled EyeRuntime.consume with active v1/v2 hosted predictors."""
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import platform
import statistics
import tempfile
import time

from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.gaze_filter import GazeSmoother
from sranipal_linux.hosted_eye import HostedEyeModules
from sranipal_linux.readout import RecordedEyeInput
from sranipal_linux.runtime_protocol import ModuleCommand
from sranipal_linux.rust_eye_predictor import RustEyePredictor
from sranipal_linux.tobii_link import UsbServiceMessage
from test_rust_eye_replay import ASSETS, gaze, image
from test_rust_hosted_eye_prediction import private_runtime


WARMUP_PAIRS = 12
MEASURED_PAIRS = 48
ORDER = ('python', 'rust', 'rust', 'python', 'rust', 'python', 'python', 'rust')


def recording():
    """Two fresh measurement events for every changing stereo image."""
    events = []
    for i in range(WARMUP_PAIRS + MEASURED_PAIRS):
        sequence = 2 + 2 * i
        levels = ((70, 85), (75, 130), (75, 70))[i % 3]
        cameras = [image(side, sequence, i + 1, level=level) for side, level in enumerate(levels)]
        gazes = [gaze(sequence + j, round((2 * i + j) * 1e6 / 120)) for j in range(2)]
        events.append([(UsbServiceMessage(0, message), offset) for message, offset in cameras + gazes])
    return events


def run(backend, events, samples):
    with tempfile.TemporaryDirectory() as name, ExitStack() as cleanup:
        root = Path(name)
        cleanup.enter_context(private_runtime(root))
        predictor = (cleanup.enter_context(RustEyePredictor(ASSETS)) if backend == 'rust'
                     else EyePipeline(ASSETS))
        owner = cleanup.enter_context(FrameLease(('eye',), directory=root))
        session = RecordedEyeInput(0, False)
        runtime = EyeRuntime(session, pipeline=predictor, publisher=owner, publish_eye_image=True,
                             gaze_smoother=GazeSmoother(), gaze_clock=lambda: 1 + session.offset / 1e6)
        cleanup.callback(runtime.close)
        hosted = HostedEyeModules(numeric_backend=backend)
        for kind in (11, 12, 14):
            hosted.create(kind, kind)
            hosted.command(ModuleCommand.INITIALIZE, kind, kind, 0, 1)
            hosted.command(ModuleCommand.START, kind, kind, 1, 2)
            if kind != 11:
                hosted.link(11, kind, True)
        runtime.attach_hosted_eye(hosted)
        for i, packets in enumerate(events):
            for index, (packet, offset) in enumerate(packets):
                session.offset = offset
                start = time.perf_counter_ns()
                runtime.consume(packet)
                elapsed = time.perf_counter_ns() - start
                if i >= WARMUP_PAIRS and index >= 2:
                    group = 'new_image' if index == 2 else 'reused_image'
                    samples[group].append(elapsed)
        cache = (predictor if backend == 'rust' else predictor.tracker).inference_cache_info
        expected = len(events)
        if (runtime.frames_published != 2 * expected or hosted.missing_raw_inputs or
            cache != {'actual_model_runs': expected, 'cache_hits': expected}):
            raise RuntimeError(f'Unexpected {backend} replay totals: {runtime.frames_published}, {cache}')


def distribution(ns):
    ordered = sorted(ns)
    return {'samples': len(ns), 'median_ms': round(statistics.median(ns) / 1e6, 3),
            'p95_ms': round(ordered[math.ceil(.95 * len(ns)) - 1] / 1e6, 3),
            'over_120hz_interval': sum(n > 1e9 / 120 for n in ns)}


def main():
    events = recording()
    samples = {backend: {'new_image': [], 'reused_image': []} for backend in set(ORDER)}
    for backend in ORDER:
        run(backend, events, samples[backend])
    stats = {backend: {kind: distribution(ns) for kind, ns in measures.items()}
             for backend, measures in samples.items()}
    print(json.dumps({
        'scope': 'Offline wearable-event decode, image prediction, SDK file publication and hosted v1/v2 updates. Stereo packet decoding, USB, client polling and rendering are outside the timer.',
        'synthetic_inputs': '60 changing stereo pairs per run, each followed by two 120 Hz timestamped wearable events',
        'architecture': platform.machine(), 'python_version': platform.python_version(),
        'openblas_num_threads': os.getenv('OPENBLAS_NUM_THREADS'),
        'warmup_pairs_discarded_per_run': WARMUP_PAIRS, 'order': ORDER, 'results': stats,
    }, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
