#!/usr/bin/env python3
"""Measure dual-lip SDK publication from a paced synthetic 60 Hz source."""
import argparse
import json
import os
import tempfile
import time

from sranipal_linux.lip_service_cli import _configure_blas_threads


class PacedCamera:
    def __init__(self, images):
        self.images = images
        self.reset()

    def reset(self):
        self.start = None
        self.sequence = -1

    def read(self):
        from sranipal_linux.lip_capture import FacialFrame
        now = time.monotonic_ns()
        if self.start is None:
            self.start = now
        next_due = self.start + ((self.sequence + 1) * 1_000_000_000 + 59) // 60
        while now < next_due:
            time.sleep((next_due - now) / 1e9)
            now = time.monotonic_ns()
        self.sequence = (now - self.start) * 60 // 1_000_000_000
        pixels = self.images[(self.sequence // 30) % len(self.images)]
        return FacialFrame(self.sequence, now, pixels)

    def close(self):
        pass


def measure(slots):
    import numpy as np
    from sranipal_linux.frame_lease import FrameLease
    from sranipal_linux.lip_runtime import FacialRuntime
    from sranipal_linux.lip_tracker import LipTrackerDual
    from sranipal_linux.lip_diagnostics import FacialDiagnosticsServer

    y, x = np.indices((400, 800))
    images = []
    for radius in (18, 55, 90, 35):
        aperture = ((x % 400 - 195 - 20*(x // 400))/133)**2 + ((y - 203)/radius)**2 < 1
        images.append(np.where(aperture, 25, 180 + x//16).astype(np.uint8).tobytes())
    camera = PacedCamera(images)
    stamps = []
    latency_ms = []
    with tempfile.TemporaryDirectory() as directory, FrameLease(('lip-v1', 'lip'), directory=directory) as writer:
        with FacialRuntime(camera, LipTrackerDual(), swap_halves=False, publisher=writer, publish_preview=True) as runtime:
            # Serialize the same diagnostic snapshots as the trial. No polling
            # client or listening socket participates in this CPU measurement.
            runtime.diagnostics_server = FacialDiagnosticsServer(directory=directory)
            runtime.camera_reported_fps = 60.
            for _ in range(15):
                runtime.step_host_monotonic()
            camera.reset()
            while camera.sequence < slots - 1:
                runtime.step_host_monotonic()
                stamp = runtime.last_frame_monotonic_ns
                due = camera.start + camera.sequence * 1_000_000_000 // 60
                stamps.append(stamp)
                latency_ms.append((stamp - due) / 1e6)
    elapsed = stamps[-1] - stamps[0]
    return {
        'source': 'synthetic 60 Hz latest frame', 'input_slots': camera.sequence + 1,
        'published': len(stamps), 'skipped': camera.sequence + 1 - len(stamps),
        'publication_hz': (len(stamps) - 1) * 1e9 / elapsed if elapsed else None,
        'p50_due_to_publication_ms': float(np.percentile(latency_ms, 50)),
        'p95_due_to_publication_ms': float(np.percentile(latency_ms, 95)),
        'publications_after_next_due': sum(ms > 1000/60 for ms in latency_ms),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--slots', type=int, default=600, help='Number of 60 Hz input slots to offer')
    parser.add_argument('--blas', choices=('inherited','service'), default='service',
                        help='Use the inherited thread settings or apply the facial service default')
    args = parser.parse_args()
    if args.slots < 2:
        parser.error('Choose at least two camera slots')
    if args.blas == 'service':
        _configure_blas_threads()
    result = measure(args.slots)
    result.update(blas_policy=args.blas, openblas_num_threads=os.environ.get('OPENBLAS_NUM_THREADS'))
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
